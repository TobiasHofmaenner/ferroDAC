"""Store integrity: an epoch's attr ``n`` is the single commit point (SI-1).

An append grows and writes the arrays first and commits ``n`` (with t1, cidx, ...)
in ONE attrs write last. A crash or a failed write in between leaves rows past
``n`` on disk: no reader may see them, and the next append must overwrite them
from the committed ``n`` (so retrying the same samples is idempotent). These pin
that discipline for the scalar and trace write paths, the hub's sync apply, and
every reader (coverage, read_raw, query, read_epoch, finalize_rollups).

The chunk-index tests (SI-2) pin that an append rebuilds a missing or short
per-chunk time index ('cidx') from the committed rows, and that readers fall back
to a full read when the index length does not match ``n``.

The last section pins that finalize_rollups reads the full raw chunks below the
committed ``n`` (which no append or repair ever rewrites) with the store lock
released, and that this changes neither its result nor its snapshot (SI-11).

The non-monotonic section (SI-6) pins that an epoch whose timestamps go backwards
(a clock step, a late backfill, a legacy epoch written before the check existed)
is FLAGGED ('nonmono'), never refused: append, finalize_rollups, coverage and
scan_nonmonotonic detect it, t0/t1 hold its min/max, and every reader returns
exactly the sorted rows of its window. The hub's apply_chunk is the exception
(resolution A3, SY-1): it REFUSES a synced chunk that goes backwards, and the
sync skips that epoch and carries on with the next.

The epoch-index section (SI-10) pins the per-source in-memory index of the epoch
attrs: a windowed read opens only the epochs it overlaps (and none just to filter
them), epochs are read in time order, and the index a store maintains on its own
writes equals what a cold reopen loads from disk.
"""

import math
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import zarr
from faults import flaky_array_setitem, flaky_calls, tear_epoch, zarr_epoch

from ferrodac.store import Resolver, StoreWriter, ZarrStore, zarrstore
from ferrodac.store.sync import LocalTransport, SyncEngine

KEY = "sim:gauge:A/p"            # carries ':' and '/' → exercises ZarrStore._gname
BASE = 1_700_000_000.0


def _filled(path, rows=1000, epoch="s1"):
    """A store with ``rows`` committed samples in one (dirty) epoch. Values are
    1..rows so a fill-value 0.0 leaking into a read is detectable."""
    st = ZarrStore(path)
    st.add_source(KEY)
    t = BASE + np.arange(rows, dtype="f8") * 0.5
    v = 1.0 + np.arange(rows, dtype="f8")
    st.append(KEY, t, v, epoch=epoch)
    return st, t, v


def _shapes(path, epoch="s1", key=KEY):
    eg = zarr_epoch(path, key, epoch)
    return eg["t"].shape[0], eg["v"].shape[0], int(eg.attrs["n"])


# -- torn appends are invisible and overwritten --------------------------------
def test_torn_resize_is_invisible_after_restart(tmp_path):
    path = tmp_path / "s"
    _, t, v = _filled(path)
    tear_epoch(path, KEY, "s1", 20)              # arrays grown to 1020, n still 1000

    st = ZarrStore(path)                          # restart
    assert st.coverage(KEY) == [(t[0], t[-1])]
    res = Resolver([st])
    rt, rv = res.read_raw(KEY, t[0] - 1.0, t[-1] + 1.0)
    assert len(rt) == 1000
    np.testing.assert_array_equal(rt, t)
    np.testing.assert_array_equal(rv, v)
    qx, qy = res.query(KEY, t[0] - 1.0, t[-1] + 1.0, max_points=200)
    assert len(qx) > 0
    assert np.nanmin(qx) >= t[0] and np.nanmax(qx) <= t[-1]
    assert not np.any(qy == 0.0)


@pytest.mark.parametrize("restart", [True, False])
def test_append_after_torn_resize_overwrites_garbage(tmp_path, caplog, restart):
    """``restart=False`` keeps the writer's cached handles (their in-memory shape
    is stale, so the old shape-based base got this case right by accident); the
    restart case is the one a crash really produces."""
    path = tmp_path / "s"
    st, t, v = _filled(path)
    tear_epoch(path, KEY, "s1", 20)
    if restart:
        st = ZarrStore(path)
    t2 = t[-1] + 0.5 + np.arange(10, dtype="f8") * 0.5
    v2 = 2000.0 + np.arange(10, dtype="f8")
    with caplog.at_level("WARNING", logger="ferrodac.store.zarrstore"):
        st.append(KEY, t2, v2, epoch="s1")

    ns_t, ns_v, n = _shapes(path)
    assert n == 1010 and ns_t >= 1010 and ns_v >= 1010   # shapes are capacities
    eg = zarr_epoch(path, KEY, "s1")
    tt, vv = eg["t"][:n], eg["v"][:n]
    assert np.all(np.diff(tt) > 0)
    assert not np.any(tt == 0.0) and not np.any(vv == 0.0)
    np.testing.assert_array_equal(tt, np.concatenate([t, t2]))
    np.testing.assert_array_equal(vv, np.concatenate([v, v2]))
    if restart:                                  # the discarded rows are reported
        assert any("uncommitted" in r.getMessage() for r in caplog.records)


def _feed_with_one_failure(monkeypatch, tmp_path, suffix, when):
    """StoreWriter(chunk=5) fed three batches of 5; one array write to ``suffix``
    fails, either on the very first append (no cached handle yet: the retry is a
    first open) or on the second flush (the retry goes through the cached
    handle). The failed flush does not escape feed() (the writer counts it in
    ``stats()["errors"]``); the writer keeps the samples pending and retries
    them, here at flush_all()."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    w = StoreWriter(st, chunk=5, flush_interval=1e9)   # flush on count only
    t = BASE + np.arange(15, dtype="f8")
    v = 1.0 + np.arange(15, dtype="f8")
    readings = [SimpleNamespace(key=KEY, t=float(a), value=float(b))
                for a, b in zip(t, v, strict=True)]
    fault = None
    if when == "first":
        fault = flaky_array_setitem(monkeypatch, suffix, times=1)
    for i in range(3):
        if when == "later" and i == 1:
            fault = flaky_array_setitem(monkeypatch, suffix, times=1)
        w.feed(readings[5 * i:5 * i + 5])
    assert w.flush_all() == []
    assert fault.raised == 1 and w.stats()["errors"] == 1
    eg = zarr_epoch(path, KEY, w._epoch)
    n = int(eg.attrs["n"])
    assert n == 15
    assert eg["t"].shape[0] == eg["v"].shape[0] == zarrstore._CHUNK   # capacity, not n
    np.testing.assert_array_equal(eg["t"][:n], t)        # no duplicates
    np.testing.assert_array_equal(eg["v"][:n], v)        # no zeros
    rt, rv = st.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, t)
    np.testing.assert_array_equal(rv, v)
    assert st.epoch_lengths()[(KEY, w._epoch)] == 15


@pytest.mark.parametrize("when", ["first", "later"])
def test_failed_v_write_retry_is_idempotent(monkeypatch, tmp_path, when):
    _feed_with_one_failure(monkeypatch, tmp_path, "/v", when)


@pytest.mark.parametrize("when", ["first", "later"])
def test_failed_t_write_retry_is_idempotent(monkeypatch, tmp_path, when):
    _feed_with_one_failure(monkeypatch, tmp_path, "/t", when)


@pytest.mark.parametrize("fail_at", [0, 4])
def test_trace_failed_write_retry_is_idempotent(monkeypatch, tmp_path, fail_at):
    """The y write of scan ``fail_at`` fails once, then the same scan is retried.
    The trace t-chunk is shrunk to 4 scans so scan 4 starts a new chunk (a new
    cidx entry); scan 0 is the first scan, which also stamps modality/m/t0."""
    monkeypatch.setattr(zarrstore, "_TCHUNK", 4)
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source("rga/scan", dtype="trace")
    x = np.arange(8.0)
    ts = BASE + np.arange(10, dtype="f8")
    for i, ti in enumerate(ts):
        if i == fail_at:
            fault = flaky_array_setitem(monkeypatch, "/y", times=1)
            with pytest.raises(OSError):
                st.append_trace("rga/scan", ti, x, np.full(8, i + 1.0), epoch="e__t0")
            assert fault.raised == 1
        st.append_trace("rga/scan", ti, x, np.full(8, i + 1.0), epoch="e__t0")

    eg = zarr_epoch(path, "rga/scan", "e__t0")
    n = int(eg.attrs["n"])
    assert n == 10
    assert eg["t"].shape[0] == zarrstore._capacity(n, eg["t"].chunks[0])   # capacities,
    assert eg["y"].shape[0] == zarrstore._capacity(n, eg["y"].chunks[0])   # not n
    tt = eg["t"][:n]
    assert np.all(np.diff(tt) > 0)
    np.testing.assert_array_equal(tt, ts)
    assert eg["y"][:n][:, 0].tolist() == [i + 1.0 for i in range(10)]
    assert eg.attrs["modality"] == "trace" and eg.attrs["t0"] == ts[0]
    cidx = eg.attrs["cidx"]
    assert len(cidx) == math.ceil(n / 4)
    assert cidx == list(ts[::4])
    blocks = st.read_raw_trace("rga/scan", 0.0, 1e12)
    assert len(blocks) == 1 and list(blocks[0][0]) == list(ts)


def _merge_then_fail(g, new_attributes):
    """What zarr 3.2 does when the metadata save itself fails: it has already
    merged the new attrs into the handle's IN-MEMORY metadata."""
    g.metadata.attributes.update(new_attributes)
    raise OSError(5, "I/O error")


@pytest.mark.parametrize("failure", ["before_merge", "after_merge"])
def test_cidx_not_duplicated_after_failed_attr_write(monkeypatch, tmp_path, failure):
    """The commit (one update_attributes) of an append that crosses a 16384-row
    chunk boundary fails once; the append is retried. ``after_merge`` models a
    failed save, which leaves the cached handle's in-memory attrs claiming the
    uncommitted n."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t = BASE + np.arange(40_000, dtype="f8") * 0.01
    v = 1.0 + np.arange(40_000, dtype="f8")
    st.append(KEY, t[:10_000], v[:10_000], epoch="s1")

    is_commit = lambda g, upd, *a, **k: upd.get("n") == 20_000   # noqa: E731
    if failure == "before_merge":
        fault = flaky_calls(monkeypatch, zarr.Group, "update_attributes", 1, match=is_commit)
    else:
        real = zarr.Group.update_attributes
        fault = SimpleNamespace(raised=[])

        def update_attributes(g, new_attributes):
            if is_commit(g, new_attributes) and not fault.raised:
                fault.raised.append(1)
                _merge_then_fail(g, new_attributes)
            return real(g, new_attributes)

        monkeypatch.setattr(zarr.Group, "update_attributes", update_attributes)
    with pytest.raises(OSError):
        st.append(KEY, t[10_000:20_000], v[10_000:20_000], epoch="s1")
    assert fault.raised == [1]
    st.append(KEY, t[10_000:20_000], v[10_000:20_000], epoch="s1")    # the retry
    st.append(KEY, t[20_000:], v[20_000:], epoch="s1")

    eg = zarr_epoch(path, KEY, "s1")
    n = int(eg.attrs["n"])
    assert n == 40_000
    np.testing.assert_array_equal(eg["t"][:n], t)
    np.testing.assert_array_equal(eg["v"][:n], v)
    assert eg.attrs["cidx"] == list(t[::16384])
    rt, _ = st.read_raw(KEY, t[16_000], t[17_000])         # bisects the index
    np.testing.assert_array_equal(rt, t[16_000:17_001])


def test_cidx_consistent_after_commit_persisted_then_raised(monkeypatch, tmp_path):
    """The commit of n=20000 reaches disk and THEN raises (e.g. a failing fsync
    after the write). The next append takes n0 from the on-disk attrs, so the
    chunk index must come from there too, not from the writer's pre-commit mirror:
    a stale mirror (cidx == [t[0]] at n0 == 20000) would skip the t[16384] entry
    and windowed reads between rows 16384 and 32767 would silently miss rows."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t = BASE + np.arange(40_000, dtype="f8") * 0.01
    v = 1.0 + np.arange(40_000, dtype="f8")
    st.append(KEY, t[:10_000], v[:10_000], epoch="s1")

    real = zarr.Group.update_attributes
    raised = []

    def update_attributes(g, new_attributes):
        out = real(g, new_attributes)                       # persisted ...
        if new_attributes.get("n") == 20_000 and not raised:
            raised.append(1)
            raise OSError(5, "I/O error")                   # ... then raised
        return out

    monkeypatch.setattr(zarr.Group, "update_attributes", update_attributes)
    with pytest.raises(OSError):
        st.append(KEY, t[10_000:20_000], v[10_000:20_000], epoch="s1")
    assert raised == [1]
    st.append(KEY, t[20_000:], v[20_000:], epoch="s1")

    eg = zarr_epoch(path, KEY, "s1")
    n = int(eg.attrs["n"])
    assert n == 40_000
    np.testing.assert_array_equal(eg["t"][:n], t)
    cidx = eg.attrs["cidx"]
    assert cidx == list(eg["t"][:n][::16384])
    assert len(cidx) == math.ceil(n / 16384)
    rt, _ = ZarrStore(path).read_raw(KEY, t[20_000], t[21_000])   # bisects the index
    assert len(rt) == 1001
    np.testing.assert_array_equal(rt, t[20_000:21_001])


# -- readers are bounded by n ---------------------------------------------------
def test_finalize_and_query_tail_bounded_by_n(tmp_path):
    """Finalize, append a dirty tail, then tear: 50 rows past n whose v is 9e9 —
    25 stamped at the last real time (inside the query window, sorted, so an
    unbounded top-up read picks them up) and 25 at 9e9 (a garbage time an
    unbounded interval split would report)."""
    path = tmp_path / "s"
    st, t, v = _filled(path)
    st.finalize_rollups(KEY, "s1")
    t2 = t[-1] + 0.5 + np.arange(100, dtype="f8") * 0.5
    st.append(KEY, t2, 1.0 + np.arange(100, dtype="f8"), epoch="s1")
    t_all = np.concatenate([t, t2])
    tear_epoch(path, KEY, "s1", 50, fill={"t": [t2[-1]] * 25 + [9e9] * 25, "v": 9e9})

    st = ZarrStore(path)                                   # restart
    qx, qy = st.query(KEY, t_all[0], t_all[-1], max_points=50)   # pyramid + raw top-up
    assert len(qx) and not np.any(qy == 9e9)
    assert np.nanmax(qx) <= t_all[-1]

    st.finalize_rollups(KEY, "s1")
    eg = zarr_epoch(path, KEY, "s1")
    n = int(eg.attrs["n"])
    assert n == 1100
    assert eg.attrs["rolled_n"] == n
    assert eg.attrs["dirty"] is False
    ivs = eg.attrs["intervals"]
    assert ivs and max(e for _, e in ivs) <= t_all[-1]
    assert st.coverage(KEY) == [(t_all[0], t_all[-1])]
    qx, qy = st.query(KEY, t_all[0], t_all[-1], max_points=50)
    assert len(qx) and not np.any(qy == 9e9)


def test_read_epoch_clamps_to_n(tmp_path):
    path = tmp_path / "s"
    st, t, v = _filled(path)
    st.add_source("rga/scan", dtype="trace")
    for i in range(3):
        st.append_trace("rga/scan", BASE + i, np.arange(4.0), np.full(4, i + 1.0),
                        epoch="e__t0")
    tear_epoch(path, KEY, "s1", 20)
    tear_epoch(path, "rga/scan", "e__t0", 5, arrays=("t", "y"))

    st = ZarrStore(path)
    n = st.epoch_lengths()[(KEY, "s1")]
    chunk = st.read_epoch(KEY, "s1", 0, n + 50)
    assert len(chunk["t"]) == n == 1000 and len(chunk["v"]) == n
    np.testing.assert_array_equal(chunk["t"], t)
    tail = st.read_epoch(KEY, "s1", 990, n + 50)
    assert len(tail["t"]) == 10
    tr = st.read_epoch("rga/scan", "e__t0", 0, 50)
    assert len(tr["t"]) == 3 and tr["y"].shape == (3, 4)


def test_dangling_epoch_name_is_skipped(tmp_path):
    """A source that lists an epoch whose group was never created (a crash in
    the old name-before-group order) must not break any reader."""
    path = tmp_path / "s"
    st, t, v = _filled(path)
    st.finalize_rollups(KEY, "s1")
    g = zarr.open_group(store=str(path), mode="a")[ZarrStore._gname(KEY)]
    g.attrs["epochs"] = list(g.attrs["epochs"]) + ["ghost"]

    st = ZarrStore(path)
    assert st.has(KEY)
    assert st.coverage(KEY) == [(t[0], t[-1])]
    rt, rv = st.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, t)
    np.testing.assert_array_equal(rv, v)
    qx, _ = st.query(KEY, 0.0, 1e12)
    assert len(qx) > 0
    assert st.read_raw_trace(KEY, 0.0, 1e12) == []
    assert st.epoch_lengths() == {(KEY, "s1"): 1000}
    st.finalize_rollups(KEY)                       # every listed epoch: skips the ghost
    assert st.dirty_epochs() == []

    # a later append to the dangling name creates the group and commits normally
    t2 = t[-1] + 100.0 + np.arange(5, dtype="f8")
    st.append(KEY, t2, np.ones(5), epoch="ghost")
    assert st.epoch_lengths()[(KEY, "ghost")] == 5
    assert ZarrStore(path).epoch_lengths()[(KEY, "ghost")] == 5


def test_append_rejects_length_mismatch(tmp_path):
    path = tmp_path / "s"
    st, t, v = _filled(path, rows=100)
    with pytest.raises(ValueError):
        st.append(KEY, t[-1] + np.arange(1, 11, dtype="f8"), np.ones(9), epoch="s1")
    assert _shapes(path) == (zarrstore._CHUNK, zarrstore._CHUNK, 100)   # untouched
    with pytest.raises(ValueError):                # nor is a new epoch created
        st.append(KEY, [1.0, 2.0], [1.0], epoch="s2")
    assert ZarrStore(path).epoch_lengths() == {(KEY, "s1"): 100}
    assert list(zarr.open_group(store=str(path), mode="r")
                [ZarrStore._gname(KEY)].attrs["epochs"]) == ["s1"]


@pytest.mark.parametrize("restart", [True, False])
def test_hub_torn_apply_chunk_resync_matches_local(tmp_path, restart):
    """A hub crashes mid apply_chunk (arrays grown +100, n not committed); after
    the next sync the hub must mirror the local store exactly. ``restart=False``
    keeps the hub's cached handles (passes by accident with a shape-based base)."""
    local = ZarrStore(tmp_path / "local")
    hub = ZarrStore(tmp_path / "hub")
    local.add_source(KEY)
    t = BASE + np.arange(200, dtype="f8")
    v = 1.0 + np.arange(200, dtype="f8")
    local.append(KEY, t[:100], v[:100], epoch="s1")
    assert SyncEngine(local, LocalTransport(hub)).sync_once() == 100

    tear_epoch(tmp_path / "hub", KEY, "s1", 100)
    if restart:
        hub = ZarrStore(tmp_path / "hub")
    local.append(KEY, t[100:], v[100:], epoch="s1")
    assert SyncEngine(local, LocalTransport(hub)).sync_once() == 100

    lt, lv = local.read_raw(KEY, 0.0, 1e12)
    ht, hv = hub.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(ht, lt)
    np.testing.assert_array_equal(hv, lv)
    assert hub.epoch_lengths() == local.epoch_lengths() == {(KEY, "s1"): 200}
    ns_t, ns_v, n = _shapes(tmp_path / "hub")
    assert n == 200 and ns_t >= 200 and ns_v >= 200          # shapes are capacities
    assert hub.coverage(KEY) == local.coverage(KEY)


# -- the dirty-epoch sweep ------------------------------------------------------
def test_dirty_epochs_lists_unfinalized_scalar_epochs(tmp_path):
    path = tmp_path / "s"
    st, t, v = _filled(path)                       # s1: dirty
    st.append(KEY, t + 1e4, v, epoch="s2")
    st.finalize_rollups(KEY, "s2")                 # s2: clean
    st.add_source("rga/scan", dtype="trace")
    st.append_trace("rga/scan", BASE, np.arange(4.0), np.ones(4), epoch="e__t0")

    st = ZarrStore(path)
    assert st.dirty_epochs() == [(KEY, "s1")]      # trace epochs have no rollups
    assert st.dirty_epochs(exclude="s1") == []
    assert st.dirty_epochs(exclude=("s1", "x")) == []
    st.finalize_rollups(KEY, "s1")
    assert st.dirty_epochs() == []


# -- the chunk index (cidx) is rebuilt or bypassed when invalid (SI-2) -----------
def _brute(t, a, b):
    """The [a, b] window of the sorted times ``t`` by a full-array searchsorted."""
    return (int(np.searchsorted(t, a, side="left")),
            int(np.searchsorted(t, b, side="right")))


@pytest.mark.parametrize("added", [40_000, 100])
def test_legacy_epoch_without_cidx_then_append_reads_all(tmp_path, added):
    """An epoch written before the chunk index existed (no 'cidx' attr) gets an
    append in a new process. The index must be rebuilt for the 40000 legacy rows
    and extended for the new ones; a missing attr used to read as an empty index,
    so the new block starts landed at positions 0.. and every windowed read in
    the legacy region (and most of the appended one) came back empty. ``added=100``
    starts no new block: the rebuilt index must be committed all the same."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t_all = BASE + np.arange(40_000 + added, dtype="f8")         # 1 Hz
    v_all = 1.0 + np.arange(40_000 + added, dtype="f8")
    st.append(KEY, t_all[:40_000], v_all[:40_000], epoch="s1")
    del zarr_epoch(path, KEY, "s1").attrs["cidx"]                # a legacy epoch

    st = ZarrStore(path)                                          # new process
    st.append(KEY, t_all[40_000:], v_all[40_000:], epoch="s1")

    eg = zarr_epoch(path, KEY, "s1")
    n = int(eg.attrs["n"])
    assert n == len(t_all)
    assert eg.attrs["cidx"] == list(t_all[::16384])
    windows = [(1_000, 2_000), (16_000, 17_000), (32_000, 33_000),   # legacy
               (39_950, min(n - 1, 40_050)),                        # the seam
               (n - 90, n - 1),                                     # appended
               (0, n - 1)]
    if added > 16_384:
        windows += [(49_000, 50_000), (65_000, 66_000)]
    for reader in (st, ZarrStore(path, mode="r")):
        for i, j in windows:
            a, b = t_all[i] - 0.25, t_all[j] + 0.25
            j0, j1 = _brute(t_all, a, b)
            rt, rv = reader.read_raw(KEY, a, b)
            np.testing.assert_array_equal(rt, t_all[j0:j1], err_msg=f"{(i, j)}")
            np.testing.assert_array_equal(rv, v_all[j0:j1], err_msg=f"{(i, j)}")


@pytest.mark.parametrize("bad", ["short", "long"])
def test_misaligned_cidx_falls_back_to_full_read(tmp_path, bad):
    """An index whose length does not match ceil(n/16384) cannot be trusted: a
    read-only opener (a hub holding legacy epochs) must fall back to the full
    read. ``short`` is exactly what the old append wrote for a legacy epoch (its
    entries at positions 0..); ``long`` carries a duplicated entry."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t = BASE + np.arange(80_000, dtype="f8")
    v = 1.0 + np.arange(80_000, dtype="f8")
    st.append(KEY, t, v, epoch="s1")
    good = list(t[::16384])
    zarr_epoch(path, KEY, "s1").attrs["cidx"] = (
        [t[49_152], t[65_536]] if bad == "short" else good[:2] + good[1:])

    ro = ZarrStore(path, mode="r")
    for i, j in [(1_000, 2_000), (16_000, 17_000), (39_950, 40_050),
                 (50_000, 51_000), (79_000, 79_999), (0, 79_999)]:
        a, b = t[i] - 0.25, t[j] + 0.25
        j0, j1 = _brute(t, a, b)
        rt, rv = ro.read_raw(KEY, a, b)
        np.testing.assert_array_equal(rt, t[j0:j1], err_msg=f"{(i, j)}")
        np.testing.assert_array_equal(rv, v[j0:j1], err_msg=f"{(i, j)}")
    qx, qy = ro.query(KEY, t[1_000], t[1_100], max_points=1_000)   # raw slice
    np.testing.assert_array_equal(qx, t[1_000:1_101])
    np.testing.assert_array_equal(qy, v[1_000:1_101])


@pytest.mark.parametrize("added", [10, 1])
def test_legacy_trace_epoch_cidx_rebuilt(tmp_path, added):
    """The trace path, with its production 4096-scan blocks: a trace epoch of 8190
    scans with no 'cidx' attr gets ``added`` more scans in a new process (10
    crosses the 8192 block start, 1 starts no new block). The legacy rows are
    laid down through a raw handle: filling two production t-chunks through
    append_trace takes ~8000 single-scan appends (30-45 s)."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source("rga/scan", dtype="trace")
    x = np.arange(4.0)
    legacy = 8_190
    ts = BASE + np.arange(legacy + added, dtype="f8")              # 1 Hz
    ys = np.repeat(1.0 + np.arange(legacy + added, dtype="f8")[:, None], 4, axis=1)
    for i in range(2):
        st.append_trace("rga/scan", ts[i], x, ys[i], epoch="e__t0")
    eg = zarr_epoch(path, "rga/scan", "e__t0")
    eg["t"].resize((legacy,))
    eg["t"][:] = ts[:legacy]
    eg["y"].resize((legacy, 4))
    eg["y"][:] = ys[:legacy]
    eg.update_attributes({"n": legacy, "t1": float(ts[legacy - 1])})
    del eg.attrs["cidx"]                                         # a legacy epoch

    st = ZarrStore(path)                                          # new process
    for i in range(legacy, legacy + added):
        st.append_trace("rga/scan", ts[i], x, ys[i], epoch="e__t0")

    eg = zarr_epoch(path, "rga/scan", "e__t0")
    n = int(eg.attrs["n"])
    assert n == legacy + added
    assert eg.attrs["cidx"] == list(ts[::4096])
    for reader in (st, ZarrStore(path, mode="r")):
        for i, j in [(100, 200), (4_000, 4_200), (8_100, n - 1), (n - 1, n - 1),
                     (0, n - 1)]:
            a, b = ts[i] - 0.25, ts[j] + 0.25
            j0, j1 = _brute(ts, a, b)
            blocks = reader.read_raw_trace("rga/scan", a, b)
            assert len(blocks) == 1, (i, j)
            bt, by, bx = blocks[0]
            np.testing.assert_array_equal(bt, ts[j0:j1], err_msg=f"{(i, j)}")
            np.testing.assert_array_equal(by, ys[j0:j1], err_msg=f"{(i, j)}")
            np.testing.assert_array_equal(bx, x)

# -- finalize reads the immutable full chunks outside the lock (SI-11) ----------
C = zarrstore._CHUNK


def _gapped(rows):
    """``rows`` timestamps at 0.5 s with two 600 s recording gaps (so the interval
    split has three pieces), and values 1..rows."""
    t = BASE + np.arange(rows, dtype="f8") * 0.5
    for cut in (rows // 3, 2 * rows // 3):
        t[cut:] += 600.0
    return t, 1.0 + np.arange(rows, dtype="f8")


def _reference_rollups(t, v, gap_k=zarrstore._GAP_K):
    """finalize_rollups' result computed directly on the committed rows:
    (levels, intervals, {tier name: array})."""
    lvl, ct, cmn, cmx = 0, t, v.copy(), v.copy()
    tiers = {}
    while len(cmn) > zarrstore._TOP:
        lvl += 1
        ct, cmn, cmx = zarrstore._downsample(ct, cmn, cmx, zarrstore._F)
        tiers.update({f"r{lvl}_t": ct, f"r{lvl}_min": cmn, f"r{lvl}_max": cmx})
    return lvl, [[s, e] for s, e in zarrstore._split_intervals(t, gap_k)], tiers


def _assert_rollups(path, t, v, n):
    """The epoch's pyramid, intervals and watermark are exactly the reference
    over t[:n], v[:n]."""
    eg = zarr_epoch(path, KEY, "s1")
    lvl, ivs, tiers = _reference_rollups(t[:n], v[:n])
    assert lvl >= 1 and eg.attrs["levels"] == lvl
    assert eg.attrs["rolled_n"] == n
    assert [list(iv) for iv in eg.attrs["intervals"]] == ivs
    assert sorted(k for k in eg.array_keys() if k.startswith("r")) == sorted(tiers)
    for name, ref in tiers.items():
        np.testing.assert_array_equal(eg[name][:], ref, err_msg=name)


def _record_raw_reads(monkeypatch, st):
    """Patch ``zarr.Array.__getitem__`` to log every read of a raw '/t' or '/v'
    array as (path, rows selected, whether this thread owns the store lock)."""
    reads = []
    real = zarr.Array.__getitem__

    def __getitem__(self, selection):
        path = str(self.path)
        if path.endswith(("/t", "/v")):
            sel = selection[0] if isinstance(selection, tuple) else selection
            reads.append((path, len(range(*sel.indices(self.shape[0]))),
                          st._lock._is_owned()))
        return real(self, selection)

    monkeypatch.setattr(zarr.Array, "__getitem__", __getitem__)
    return reads


def test_finalize_reads_full_chunks_without_lock(monkeypatch, tmp_path):
    """A 3.5-chunk epoch: the 3 full chunks of t and v are read with the store
    lock released; only the half-chunk tail is read under it."""
    path = tmp_path / "s"
    rows = 3 * C + C // 2
    st, t, v = _filled(path, rows=rows)
    reads = _record_raw_reads(monkeypatch, st)
    st.finalize_rollups(KEY, "s1")
    monkeypatch.undo()

    assert {p.rsplit("/", 1)[1] for p, _, _ in reads} == {"t", "v"}
    assert all(not locked for _, n, locked in reads if n > C), reads
    assert all(n <= C for _, n, locked in reads if locked), reads
    assert sum(n for _, n, locked in reads if not locked) == 2 * 3 * C, reads
    assert sum(n for _, n, _ in reads) == 2 * rows, reads   # each row read once
    _assert_rollups(path, t, v, rows)


@pytest.mark.parametrize("unlocked", [True, False], ids=["unlocked", "revert-flag"])
@pytest.mark.parametrize("rows", [3 * C + C // 2, 2 * C, C + 1, C // 2])
def test_finalize_result_unchanged(monkeypatch, tmp_path, rows, unlocked):
    """Splitting the snapshot into an unlocked head and a locked tail changes
    nothing: levels, intervals, rolled_n and every tier equal the reference over
    the committed rows, for chunk-aligned, just-past-aligned and sub-chunk epochs,
    with garbage rows past n left on disk by a torn append (never read). The
    revert flag (fully locked read) gives the same result."""
    monkeypatch.setattr(zarrstore, "_FINALIZE_UNLOCKED_READ", unlocked)
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t, v = _gapped(rows)
    st.append(KEY, t, v, epoch="s1")
    tear_epoch(path, KEY, "s1", 100, fill=9e9)    # uncommitted rows past n
    st.finalize_rollups(KEY, "s1")
    _assert_rollups(path, t, v, rows)
    assert len(zarr_epoch(path, KEY, "s1").attrs["intervals"]) == 3
    assert zarr_epoch(path, KEY, "s1").attrs["dirty"] is False


@pytest.mark.parametrize("layout", ["mismatched-chunks", "sharded"])
def test_finalize_locked_read_fallback(monkeypatch, tmp_path, layout):
    """Raw arrays whose t and v chunking differ, or that carry a sharding codec
    (a chunk write rewrites its whole shard, below n too), are snapshot whole
    under the lock, with the same result."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    eg = zarr.open_group(store=str(path), mode="a")[ZarrStore._gname(KEY)] \
        .require_group("s1")
    if layout == "mismatched-chunks":
        eg.create_array("t", shape=(0,), chunks=(C,), dtype="f8")
        eg.create_array("v", shape=(0,), chunks=(C // 2,), dtype="f8")
    else:
        for name in ("t", "v"):
            eg.create_array(name, shape=(0,), chunks=(C // 4,), shards=(C,), dtype="f8")
    rows = 2 * C + C // 2
    t, v = _gapped(rows)
    st.append(KEY, t, v, epoch="s1")
    reads = _record_raw_reads(monkeypatch, st)
    st.finalize_rollups(KEY, "s1")
    monkeypatch.undo()

    assert reads and all(locked for _, _, locked in reads), reads
    assert sum(n for _, n, _ in reads) == 2 * rows, reads
    _assert_rollups(path, t, v, rows)


def test_finalize_snapshot_ignores_append_during_unlocked_read(monkeypatch, tmp_path):
    """An append that lands while finalize reads the head chunks unlocked (it
    rewrites the partial tail chunk, grows both arrays and commits a new n) does
    not reach the snapshot: the pyramid covers the rows committed at the
    snapshot, rolled_n says so, and the epoch stays dirty until the next finalize."""
    path = tmp_path / "s"
    rows = 2 * C + C // 2
    st, t, v = _filled(path, rows=rows)
    t2 = t[-1] + 0.5 + np.arange(C, dtype="f8") * 0.5
    v2 = 1.0 + rows + np.arange(C, dtype="f8")
    fired = []
    real = zarr.Array.__getitem__

    def __getitem__(self, selection):
        if not fired and not st._lock._is_owned() and str(self.path).endswith("/t"):
            fired.append(True)
            st.append(KEY, t2, v2, epoch="s1")    # lands between snapshot and head read
        return real(self, selection)

    monkeypatch.setattr(zarr.Array, "__getitem__", __getitem__)
    st.finalize_rollups(KEY, "s1")
    monkeypatch.undo()

    assert fired, "finalize never read raw data with the lock released"
    _assert_rollups(path, t, v, rows)
    eg = zarr_epoch(path, KEY, "s1")
    assert int(eg.attrs["n"]) == rows + C and eg.attrs["dirty"] is True
    st.finalize_rollups(KEY, "s1")                 # the next finalize catches up
    t_all, v_all = np.concatenate([t, t2]), np.concatenate([v, v2])
    _assert_rollups(path, t_all, v_all, rows + C)
    assert zarr_epoch(path, KEY, "s1").attrs["dirty"] is False


def test_finalize_thread_concurrent_with_appends(tmp_path):
    """The unlocked head read is zarr I/O running alongside the writer's locked
    zarr I/O on the same arrays: a finalize thread looping against an appending
    writer never fails, and a final finalize matches the reference exactly."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    stop = threading.Event()
    errors, done = [], {"rows": 0, "passes": 0}
    block = 3000

    def write():
        try:
            while not stop.is_set():
                i = done["rows"]
                st.append(KEY, BASE + (i + np.arange(block, dtype="f8")) * 0.5,
                          1.0 + i + np.arange(block, dtype="f8"), epoch="s1")
                done["rows"] = i + block
        except Exception as e:                      # noqa: BLE001
            errors.append(e)

    def finalize():
        try:
            while not stop.is_set():
                st.finalize_rollups(KEY, "s1")
                done["passes"] += 1
        except Exception as e:                      # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write), threading.Thread(target=finalize)]
    for th in threads:
        th.start()
    # Run until the writer has crossed a chunk boundary and the finalizer has
    # overlapped it at least twice -- a condition, not a wall-clock budget, so a
    # loaded CI box only makes the test slower, never fail. 20 s is a generous cap.
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and not errors:
        if done["passes"] >= 2 and done["rows"] > C:
            break
        time.sleep(0.02)
    stop.set()
    for th in threads:
        th.join(10)
    assert not any(th.is_alive() for th in threads)
    assert not errors, errors
    assert done["passes"] >= 2 and done["rows"] > C, done

    st.finalize_rollups(KEY, "s1")
    n = done["rows"]
    t_all = BASE + np.arange(n, dtype="f8") * 0.5
    _assert_rollups(path, t_all, 1.0 + np.arange(n, dtype="f8"), n)
    assert zarr_epoch(path, KEY, "s1").attrs["dirty"] is False


# -- non-monotonic epochs: flagged, never refused, read sorted (SI-6) -----------
def _sorted_window(t, v, a, b):
    """The brute-force answer for an epoch whose times go backwards: every row
    with a <= t <= b, in time order (stable, so equal stamps keep row order)."""
    sel = np.flatnonzero((t >= a) & (t <= b))
    order = np.argsort(t[sel], kind="stable")
    return t[sel][order], v[sel][order]


def _sorted_split(t):
    """coverage() of one epoch holding ``t``: the gap split of its SORTED times."""
    return [(float(s), float(e))
            for s, e in zarrstore._split_intervals(np.sort(t), zarrstore._GAP_K)]


def _assert_reads_exact(reader, t, v, seed=6, windows=50):
    """read_raw over ``windows`` random windows equals the sorted brute-force
    mask; query's finite x never goes backwards (raw and downsampled); coverage
    is the split of the sorted times."""
    rng = np.random.default_rng(seed)
    for _ in range(windows):
        a, b = np.sort(rng.uniform(t.min() - 5.0, t.max() + 5.0, 2))
        et, ev = _sorted_window(t, v, a, b)
        rt, rv = reader.read_raw(KEY, a, b)
        np.testing.assert_array_equal(rt, et, err_msg=f"{(a, b)}")
        np.testing.assert_array_equal(rv, ev, err_msg=f"{(a, b)}")
    rt, rv = reader.read_raw(KEY, t.min() - 1.0, t.max() + 1.0)
    np.testing.assert_array_equal(rt, np.sort(t, kind="stable"))
    for max_points in (10 * len(t), 20):              # raw slice, then bucketed
        qx, _ = reader.query(KEY, t.min() - 1.0, t.max() + 1.0, max_points=max_points)
        fx = qx[np.isfinite(qx)]
        assert len(fx) and np.all(np.diff(fx) >= 0), max_points
    assert reader.coverage(KEY) == _sorted_split(t)


def _legacy_nonmono(path, rows=3000, step=1500.0, key=KEY, finalized=False):
    """A scalar epoch 's1' whose clock stepped back ``step`` s two thirds in,
    written through raw zarr the way a store before SI-6 left it: rows committed
    with n, t0/t1 the FIRST/LAST rows (not min/max), a valid chunk index, no
    flag. ``finalized`` adds what a finalize before SI-6 left: dirty False,
    rolled_n = rows, and a pyramid and cached intervals computed from the
    UNSORTED times. Returns (t, v)."""
    st = ZarrStore(path)
    st.add_source(key)
    t = BASE + np.arange(rows, dtype="f8")
    t[2 * rows // 3:] -= step
    v = 1.0 + np.arange(rows, dtype="f8")
    g = zarr.open_group(store=str(path), mode="a")[ZarrStore._gname(key)]
    eg = g.require_group("s1")
    for name, data in (("t", t), ("v", v)):
        eg.create_array(name, shape=(rows,), chunks=(C,), dtype="f8")
        eg[name][:] = data
    attrs = {"n": rows, "t0": float(t[0]), "t1": float(t[-1]),
             "dirty": True, "cidx": [float(x) for x in t[::C]]}
    if finalized:
        lvl, ivs, tiers = _reference_rollups(t, v)   # over the unsorted rows
        for name, arr in tiers.items():
            eg.create_array(name, shape=arr.shape, chunks=(C,), dtype=arr.dtype)
            eg[name][:] = arr
        attrs.update({"dirty": False, "levels": lvl, "rolled_n": rows,
                      "intervals": ivs})
    eg.update_attributes(attrs)
    g.attrs["epochs"] = ["s1"]
    return t, v


@pytest.mark.parametrize("blocks", [[(0, 100), (50, 150), (200, 250)],
                                    [(0, 100), (200, 250), (50, 150)]],
                         ids=["overlap", "late-backfill"])
def test_out_of_order_append_flags_and_reads_exact(tmp_path, blocks):
    """Three appends whose times overlap or go back (``late-backfill`` ends on
    the backward block, so its LAST sample is not its maximum). The epoch is
    flagged, t0/t1 are its min/max, and every reader (the writer, a read-only
    reopen) returns exactly the sorted rows, before and after finalize."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    parts = [BASE + np.arange(lo, hi, dtype="f8") for lo, hi in blocks]
    t = np.concatenate(parts)
    v = 1.0 + np.arange(len(t), dtype="f8")          # unique per row
    i = 0
    for p in parts:
        st.append(KEY, p, v[i:i + len(p)], epoch="s1")   # never raises
        i += len(p)
    for phase in ("appended", "finalized"):
        if phase == "finalized":
            st.finalize_rollups(KEY, "s1")
            assert zarr_epoch(path, KEY, "s1").attrs["levels"] == 0
        a = zarr_epoch(path, KEY, "s1").attrs
        assert a["nonmono"] is True, phase
        assert (a["t0"], a["t1"]) == (t.min(), t.max()), phase
        assert int(a["n"]) == len(t)
        for reader in (st, ZarrStore(path, mode="r")):
            _assert_reads_exact(reader, t, v)


def test_in_order_epoch_is_not_flagged(tmp_path):
    """Equal stamps (within a batch and across appends) are not a step back:
    the epoch stays unflagged and t0/t1 are its first/last rows as before."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    st.append(KEY, BASE + np.array([0.0, 1.0, 1.0, 2.0]), np.arange(4.0), epoch="s1")
    st.append(KEY, BASE + np.array([2.0, 3.0]), np.arange(2.0), epoch="s1")
    st.finalize_rollups(KEY, "s1")
    assert ZarrStore(path).coverage(KEY) == [(BASE, BASE + 3.0)]
    a = zarr_epoch(path, KEY, "s1").attrs
    assert "nonmono" not in a
    assert (a["t0"], a["t1"]) == (BASE, BASE + 3.0)


def test_legacy_nonmonotonic_epoch_flagged_by_finalize(tmp_path):
    """An epoch written before SI-6 with a backward clock step (no flag, t1 =
    its last row) is flagged by the next finalize, which builds no pyramid
    (levels 0), caches the split of the sorted times and repairs t0/t1 to the
    min/max. Every read is then exact, including the window past the old t1."""
    path = tmp_path / "s"
    t, v = _legacy_nonmono(path)
    assert t[-1] < t.max()                          # the old t1 hid the top 500 s
    st = ZarrStore(path)                            # a new process
    st.finalize_rollups(KEY, "s1")
    a = zarr_epoch(path, KEY, "s1").attrs
    assert a["nonmono"] is True
    assert a["levels"] == 0
    assert a["rolled_n"] == len(t) and a["dirty"] is False
    assert [tuple(iv) for iv in a["intervals"]] == _sorted_split(t)
    assert (a["t0"], a["t1"]) == (t.min(), t.max())
    for reader in (st, ZarrStore(path, mode="r")):
        _assert_reads_exact(reader, t, v)
    rt, rv = st.read_raw(KEY, t[-1] + 0.5, t.max())  # past the legacy t1
    np.testing.assert_array_equal(rt, np.sort(t[t > t[-1]]))


def test_coverage_flags_legacy_nonmonotonic_epoch_best_effort(tmp_path):
    """coverage()'s full re-split of a legacy epoch detects the step back: a
    read-only opener cannot write the flag but still answers from the sorted
    times (and reads exactly); a writable opener writes the flag and min/max."""
    path = tmp_path / "s"
    t, v = _legacy_nonmono(path)
    ro = ZarrStore(path, mode="r")
    assert ro.coverage(KEY) == _sorted_split(t)     # no raise on the failed write
    assert "nonmono" not in zarr_epoch(path, KEY, "s1").attrs
    st = ZarrStore(path)
    assert st.coverage(KEY) == _sorted_split(t)
    a = zarr_epoch(path, KEY, "s1").attrs
    assert a["nonmono"] is True and (a["t0"], a["t1"]) == (t.min(), t.max())
    _assert_reads_exact(ZarrStore(path, mode="r"), t, v)


def test_scan_nonmonotonic_flags_legacy_epochs(tmp_path):
    """The explicit maintenance scan flags every epoch (scalar or trace) whose
    committed times go backwards, repairs its t0/t1, leaves ordered epochs
    alone, reports progress per epoch, and finds nothing on a second pass."""
    path = tmp_path / "s"
    t, v = _legacy_nonmono(path)
    st = ZarrStore(path)
    st.add_source("ok")
    st.append("ok", BASE + np.arange(10.0), np.arange(10.0), epoch="s1")
    st.add_source("rga/scan", dtype="trace")
    ts = BASE + np.arange(6, dtype="f8")
    st.append_traces("rga/scan", ts, np.arange(3.0), np.ones((6, 3)), epoch="e__t0")
    tr = zarr_epoch(path, "rga/scan", "e__t0")
    tr["t"][:6] = ts[[0, 1, 2, 5, 3, 4]]            # a legacy scan written late
    tr.update_attributes({"t1": float(ts[4])})

    st = ZarrStore(path)
    seen = []
    assert st.scan_nonmonotonic(progress=lambda i, n: seen.append((i, n))) == 2
    assert seen == [(1, 3), (2, 3), (3, 3)]
    a = zarr_epoch(path, KEY, "s1").attrs
    assert a["nonmono"] is True and (a["t0"], a["t1"]) == (t.min(), t.max())
    a = zarr_epoch(path, "rga/scan", "e__t0").attrs
    assert a["nonmono"] is True and a["t1"] == ts[5]
    assert "nonmono" not in zarr_epoch(path, "ok", "s1").attrs
    assert st.scan_nonmonotonic() == 0
    _assert_reads_exact(st, t, v)


def test_scan_nonmonotonic_flags_finalized_legacy_epoch(tmp_path):
    """A legacy epoch FINALIZED before SI-6 cached the split of its unsorted
    times (which ends at the last row, under-reporting the span) and a pyramid
    over them. Clean (dirty False), so coverage trusts that cache and never
    re-reads t until the epoch is flagged: no automatic scan finds it. Once
    scan_nonmonotonic flags it, coverage splits the sorted times instead of the
    cache, for the writer (its memo of the old answer marked stale) and a
    read-only reopen, and every read is exact."""
    path = tmp_path / "s"
    t, v = _legacy_nonmono(path, finalized=True)
    unsorted = [(float(s), float(e))
                for s, e in zarrstore._split_intervals(t, zarrstore._GAP_K)]
    assert unsorted != _sorted_split(t)
    st = ZarrStore(path)
    assert st.coverage(KEY) == unsorted              # the legacy cache, trusted
    assert st.scan_nonmonotonic() == 1
    a = zarr_epoch(path, KEY, "s1").attrs
    assert a["nonmono"] is True and a["dirty"] is False and a["levels"] >= 1
    for reader in (st, ZarrStore(path, mode="r")):
        assert reader.coverage(KEY) == _sorted_split(t)
        _assert_reads_exact(reader, t, v)


def test_flagged_epoch_with_pyramid_query_ignores_levels(tmp_path):
    """An epoch finalized in order (a pyramid) then appended a block that goes
    back in time is flagged and dirty, but its levels and rolled_n are still
    those of the ordered prefix. query must ignore both and envelope the sorted
    masked rows: a pyramid slice topped up with the raw tail past rolled_n would
    put the backward block after the end of the envelope (x going back). The
    block's values sit above every other value, so the envelope's max is the
    block's. The same holds after the next finalize (levels 0)."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t_ok = BASE + np.arange(20000, dtype="f8")
    v_ok = np.sin(np.arange(20000) / 50.0)           # in [-1, 1]
    st.append(KEY, t_ok, v_ok, epoch="s1")
    st.finalize_rollups(KEY, "s1")
    assert zarr_epoch(path, KEY, "s1").attrs["levels"] >= 1
    spike = 10.0
    t_back = BASE + 5000.5 + np.arange(300, dtype="f8")
    st.append(KEY, t_back, np.full(300, spike), epoch="s1")
    t = np.concatenate([t_ok, t_back])
    v = np.concatenate([v_ok, np.full(300, spike)])
    a = zarr_epoch(path, KEY, "s1").attrs
    assert a["nonmono"] is True and a["dirty"] is True
    assert a["levels"] >= 1 and a["rolled_n"] == len(t_ok)
    for phase in ("appended", "refinalized"):
        if phase == "refinalized":
            st.finalize_rollups(KEY, "s1")
            assert zarr_epoch(path, KEY, "s1").attrs["levels"] == 0
        for reader in (st, ZarrStore(path, mode="r")):
            qx, qy = reader.query(KEY, t.min() - 1.0, t.max() + 1.0, max_points=200)
            fx = qx[np.isfinite(qx)]
            assert len(fx) and np.all(np.diff(fx) >= 0), phase
            assert np.nanmax(qy) == spike, phase
            _assert_reads_exact(reader, t, v)


@pytest.mark.parametrize("chunk", [60, 1000], ids=["across-pushes", "within-push"])
def test_hub_refuses_nonmonotonic_chunk_and_sync_continues(tmp_path, chunk):
    """A local epoch whose clock stepped back (rewritten through raw zarr: no
    flag, so the sync does not exclude it) reaches the hub, which REFUSES the
    chunk that goes backwards (resolution A3): the engine reports the epoch as
    rejected and the next epoch still syncs. The hub keeps only the monotonic
    prefix and never stores, so never flags, a backward step. ``chunk=60`` puts
    the step at a push boundary (below the hub epoch's t1), ``1000`` inside one
    push (the chunk's own diff)."""
    lp = tmp_path / "local"
    local = ZarrStore(lp)
    local.add_source(KEY)
    t1 = BASE + np.arange(100, dtype="f8")
    v1 = 1.0 + np.arange(100, dtype="f8")
    t2 = BASE + 1000.0 + np.arange(50, dtype="f8")
    v2 = 500.0 + np.arange(50, dtype="f8")
    local.append(KEY, t1, v1, epoch="s1")
    local.append(KEY, t2, v2, epoch="s2")
    bad = t1.copy()
    bad[60:] -= 30.0                                 # clock stepped back 30 s at row 60
    zarr_epoch(lp, KEY, "s1")["t"][:len(bad)] = bad  # n, t0/t1 untouched, no flag

    local = ZarrStore(lp)
    hub = ZarrStore(tmp_path / "hub")
    eng = SyncEngine(local, LocalTransport(hub), chunk=chunk)
    kept = 60 if chunk == 60 else 0                  # the prefix before the step
    assert eng.sync_once() == kept + 50
    assert (KEY, "s1") in eng.last_report["rejected"]
    want = {(KEY, "s2"): 50}
    if kept:
        want[(KEY, "s1")] = kept
    assert hub.epoch_lengths() == want
    for ep in want:
        assert "nonmono" not in zarr_epoch(tmp_path / "hub", KEY, ep[1]).attrs
    ht, hv = hub.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(ht, np.concatenate([bad[:kept], t2]))
    np.testing.assert_array_equal(hv, np.concatenate([v1[:kept], v2]))
    assert eng.sync_once() == 0                      # the refused epoch is not retried


def test_flagged_trace_epoch_read_raw_trace_exact(tmp_path):
    """Trace epochs: a late single scan (append_trace, caught against the
    committed t1) and a batch with a step back inside it (append_traces) flag
    their epochs with t0/t1 as min/max; read_raw_trace returns every scan in a
    window, sorted, with its own row of Y."""
    path = tmp_path / "s"
    src = "rga/scan"
    st = ZarrStore(path)
    st.add_source(src, dtype="trace")
    x = np.arange(4.0)
    t_a = BASE + np.array([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 4.5, 10, 11, 12, 13, 14, 7.25])
    t_b = BASE + 100.0 + np.array([0, 1, 2, 3, 1.5, 4, 5, 2.5])
    y_a = (1.0 + np.arange(len(t_a)))[:, None] * np.ones(4)   # unique per scan
    y_b = (100.0 + np.arange(len(t_b)))[:, None] * np.ones(4)
    st.append_traces(src, t_a[:10], x, y_a[:10], epoch="e__t0")
    for i in range(10, len(t_a)):
        st.append_trace(src, t_a[i], x, y_a[i], epoch="e__t0")
    st.append_traces(src, t_b, x, y_b, epoch="e__t1")
    ref = {"e__t0": (t_a, y_a), "e__t1": (t_b, y_b)}
    for ep, (te, _) in ref.items():
        a = zarr_epoch(path, src, ep).attrs
        assert a["nonmono"] is True, ep
        assert (a["t0"], a["t1"]) == (te.min(), te.max()), ep
    rng = np.random.default_rng(7)
    windows = [(BASE - 1.0, BASE + 200.0), (BASE + 9.5, BASE + 14.0),
               (BASE + 101.0, BASE + 103.0)]
    windows += [tuple(np.sort(rng.uniform(BASE - 2.0, BASE + 106.0, 2))) for _ in range(40)]
    for reader in (st, ZarrStore(path, mode="r")):
        for a, b in windows:
            got = {}
            for bt, by, bx in reader.read_raw_trace(src, a, b):
                np.testing.assert_array_equal(bx, x)
                ep = "e__t0" if bt[0] < BASE + 50.0 else "e__t1"
                got[ep] = (bt, by)
            for ep, (te, ye) in ref.items():
                et, ey = _sorted_window(te, ye, a, b)
                if not len(et):
                    assert ep not in got, (ep, a, b)
                    continue
                bt, by = got[ep]
                np.testing.assert_array_equal(bt, et, err_msg=f"{ep} {(a, b)}")
                np.testing.assert_array_equal(by, ey, err_msg=f"{ep} {(a, b)}")


# -- the per-source epoch metadata index (SI-10) --------------------------------
TR = "rga/scan"


def _epochs(path, count=50, rows=600):
    """A store with ``count`` scalar epochs 's0', 's1', ... of ``rows`` samples
    at 1 s, 300 s apart. Returns (st, ts, vs), the times and values per epoch."""
    st = ZarrStore(path)
    st.add_source(KEY)
    ts, vs = [], []
    for i in range(count):
        t = BASE + i * (rows + 300.0) + np.arange(rows, dtype="f8")
        v = 1.0 + i * rows + np.arange(rows, dtype="f8")
        st.append(KEY, t, v, epoch=f"s{i}")
        ts.append(t)
        vs.append(v)
    return st, ts, vs


def _log_opens(monkeypatch):
    """Patch ``zarr.Group.__getitem__`` to log the store path of every group or
    array it opens."""
    opened = []
    real = zarr.Group.__getitem__

    def __getitem__(self, key):
        opened.append(f"{self.path}/{key}".lstrip("/"))
        return real(self, key)

    monkeypatch.setattr(zarr.Group, "__getitem__", __getitem__)
    return opened


def test_narrow_query_opens_only_overlapping_epochs(monkeypatch, tmp_path):
    """50 epochs, a narrow window inside the last one. Once the source's index
    is loaded (the warm-up), query and read_raw each open at most 3 groups or
    arrays, all of that one epoch, where they used to open every listed epoch
    group to filter on its attrs. The writer holds the epoch's array handles; a
    reopened store (a new process) opens its arrays fresh."""
    path = tmp_path / "s"
    writer, ts, vs = _epochs(path)
    t, v = ts[-1], vs[-1]
    last = f"{ZarrStore._gname(KEY)}/s49"
    for name, st in (("writer", writer), ("reopened", ZarrStore(path))):
        st.query(KEY, t[10], t[20])                # warm-up: loads the index
        st.read_raw(KEY, t[10], t[20])
        opened = _log_opens(monkeypatch)
        qx, qy = st.query(KEY, t[100], t[130])
        q_opens = list(opened)
        opened.clear()
        rt, rv = st.read_raw(KEY, t[100], t[130])
        r_opens = list(opened)
        monkeypatch.undo()

        assert len(q_opens) <= 3 and len(r_opens) <= 3, (name, q_opens, r_opens)
        assert all(p == last or p.startswith(last + "/") for p in q_opens + r_opens), name
        np.testing.assert_array_equal(rt, t[100:131])
        np.testing.assert_array_equal(rv, v[100:131])
        np.testing.assert_array_equal(qx, t[100:131])   # raw: the window is narrow
        np.testing.assert_array_equal(qy, v[100:131])


def _raw_epoch(path, key, epoch, t, v, **attrs):
    """Write one scalar epoch through raw zarr, the way an older version of the
    store left it: committed n, t0/t1 the first/last rows, a valid chunk index,
    plus ``attrs``; the epoch name is appended to the source's list."""
    g = zarr.open_group(store=str(path), mode="a")[ZarrStore._gname(key)]
    eg = g.require_group(epoch)
    for name, data in (("t", t), ("v", v)):
        eg.create_array(name, shape=(len(data),), chunks=(C,), dtype="f8")
        eg[name][:] = data
    eg.update_attributes({"n": len(t), "t0": float(t[0]), "t1": float(t[-1]),
                          "cidx": [float(x) for x in t[::C]], **attrs})
    g.attrs["epochs"] = list(g.attrs["epochs"]) + [epoch]


def test_epoch_index_tracks_append_and_finalize(tmp_path):
    """The warm store loads its index early and then writes: appends, new
    epochs (a pin-like one holding older data), trace scans, finalize, a
    backward append (the nonmono flag), the coverage migration of a legacy
    epoch with no cached intervals and the scan_nonmonotonic flag of a legacy
    finalized one. After each phase its query, read_raw, read_raw_trace, has
    and coverage (100 random windows over the run) and the index itself equal a
    cold ZarrStore(root)'s, which loads everything from disk."""
    path = tmp_path / "s"
    rng = np.random.default_rng(10)
    st = ZarrStore(path)
    st.add_source(KEY)
    st.add_source(TR, dtype="trace")
    t_l1 = BASE - 30_000.0 + np.arange(2000, dtype="f8")          # legacy, clean,
    _raw_epoch(path, KEY, "L1", t_l1, np.cos(t_l1), dirty=False, levels=0)  # no intervals
    t_l2 = BASE - 20_000.0 + np.arange(2000, dtype="f8")
    t_l2[1500:] -= 800.0                                          # legacy, finalized,
    _raw_epoch(path, KEY, "L2", t_l2, np.sin(t_l2), dirty=False, levels=0,   # unflagged
               rolled_n=2000, intervals=[[float(t_l2[0]), float(t_l2[-1])]])
    st = ZarrStore(path)                           # a new process over the legacy store
    clock = [BASE]

    def scalar(epoch, rows, back=0.0, at=None):
        t0 = (clock[0] if at is None else at) - back
        t = t0 + np.arange(rows, dtype="f8")
        if at is None:
            clock[0] = max(clock[0], float(t[-1]) + 1.0)
        st.append(KEY, t, rng.normal(size=rows), epoch=epoch)

    def scans(epoch, k, width):
        t = clock[0] + np.arange(k, dtype="f8")
        clock[0] = float(t[-1]) + 1.0
        st.append_traces(TR, t, np.arange(float(width)), rng.normal(size=(k, width)),
                         epoch=epoch)

    def check(windows):
        cold = ZarrStore(path)
        for key in (KEY, TR, "nope"):
            assert st.has(key) == cold.has(key), key
            assert st.coverage(key) == cold.coverage(key), key
        lo, hi = BASE - 31_000.0, clock[0] + 10.0
        for i in range(windows):                   # widths log-uniform, 1 s .. all
            width = 10.0 ** rng.uniform(0.0, np.log10(hi - lo))
            a = rng.uniform(lo - 0.5 * width, hi - 0.5 * width)
            b = a + width
            mp = (2000, 40)[i % 2]                 # raw-ish, then through the pyramid
            wx, wy = st.query(KEY, a, b, max_points=mp)
            cx, cy = cold.query(KEY, a, b, max_points=mp)
            np.testing.assert_array_equal(wx, cx, err_msg=f"{(a, b, mp)}")
            np.testing.assert_array_equal(wy, cy, err_msg=f"{(a, b, mp)}")
            for w, c in zip(st.read_raw(KEY, a, b), cold.read_raw(KEY, a, b), strict=True):
                np.testing.assert_array_equal(w, c, err_msg=f"{(a, b)}")
            wb, cb = st.read_raw_trace(TR, a, b), cold.read_raw_trace(TR, a, b)
            assert len(wb) == len(cb)
            for w, c in zip(wb, cb, strict=True):
                for wa, ca in zip(w, c, strict=True):
                    np.testing.assert_array_equal(wa, ca)
        for key in (KEY, TR):                      # the maintained index == a cold load
            assert st._epoch_index(key) == cold._epoch_index(key), key

    check(10)                                      # loads the warm index; migrates L1
    assert "intervals" in st._epoch_index(KEY)["L1"]
    scalar("s1", 3000)
    scans("e__t0", 5, 4)
    check(15)
    st.finalize_rollups(KEY, "s1")
    scalar("s1", 200)                              # dirty again, past rolled_n
    clock[0] += 5000.0                             # a recording gap
    scalar("s2", 1500)                             # a new epoch, index already loaded
    scans("e__t1", 3, 6)                           # a new trace epoch (axis change)
    scalar("pin-1", 400, at=BASE - 10_000.0)       # older data in a newer epoch
    check(25)
    scalar("s2", 100, back=50.0)                   # goes back: flags s2 nonmono
    assert st._epoch_index(KEY)["s2"].get("nonmono") is True
    assert st.scan_nonmonotonic() == 1             # flags legacy L2
    check(25)
    st.finalize_rollups(KEY)                       # every epoch
    scans("e__t1", 2, 6)
    scalar("s2", 300)
    check(25)


@pytest.mark.parametrize("finalized", [False, True])
def test_query_x_time_ordered_across_epochs(tmp_path, finalized):
    """An epoch holding OLDER data created after a newer one (the way a pin
    does): query stitches epochs in time order, so its finite x never goes
    backwards (raw and through the pyramid), and read_raw_trace returns its
    per-epoch blocks in time order too; for the writer and a reopen alike."""
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    new = BASE + 10_000.0 + np.arange(3000, dtype="f8")
    old = BASE + np.arange(3000, dtype="f8")
    st.append(KEY, new, np.sin(new), epoch="s1")
    st.append(KEY, old, np.cos(old), epoch="pin-1")
    st.add_source(TR, dtype="trace")
    st.append_traces(TR, new[:5], np.arange(3.0), np.ones((5, 3)), epoch="e__t0")
    st.append_traces(TR, old[:5], np.arange(4.0), np.ones((5, 4)), epoch="e__pin")
    if finalized:
        st.finalize_rollups(KEY)
    for reader in (st, ZarrStore(path, mode="r")):
        for max_points in (10_000, 100):
            qx, _ = reader.query(KEY, old[0] - 1.0, new[-1] + 1.0, max_points=max_points)
            fx = qx[np.isfinite(qx)]
            assert len(fx) and np.all(np.diff(fx) >= 0), max_points
            assert fx[0] <= old[-1] and fx[-1] >= new[0]   # both epochs present
        rt, _ = reader.read_raw(KEY, old[0], new[-1])
        np.testing.assert_array_equal(rt, np.concatenate([old, new]))
        starts = [b[0][0] for b in reader.read_raw_trace(TR, 0.0, 1e12)]
        assert starts == [old[0], new[0]]


def test_index_skips_missing_epoch_group(tmp_path):
    """A dangling epoch name listed between two real epochs (a crash in the old
    name-before-group order) is not in the index: every reader answers from the
    real epochs with no KeyError. A later append to that name creates its group
    and commits; the warm index picks it up in its listed place, as a cold
    reopen does."""
    path = tmp_path / "s"
    st, t, v = _filled(path)
    t2 = t[-1] + 1000.0 + np.arange(100, dtype="f8")
    v2 = 5000.0 + np.arange(100, dtype="f8")
    st.append(KEY, t2, v2, epoch="s2")
    g = zarr.open_group(store=str(path), mode="a")[ZarrStore._gname(KEY)]
    g.attrs["epochs"] = ["s1", "ghost", "s2"]

    st = ZarrStore(path)
    assert list(st._epoch_index(KEY)) == ["s1", "s2"]
    assert st.has(KEY)
    assert st.coverage(KEY) == [(t[0], t[-1]), (t2[0], t2[-1])]
    rt, rv = st.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, np.concatenate([t, t2]))
    np.testing.assert_array_equal(rv, np.concatenate([v, v2]))
    qx, _ = st.query(KEY, 0.0, 1e12, max_points=10_000)
    np.testing.assert_array_equal(qx[np.isfinite(qx)], np.concatenate([t, t2]))
    assert st.read_raw_trace(KEY, 0.0, 1e12) == []

    t3 = t2[-1] + 1000.0 + np.arange(50, dtype="f8")
    st.append(KEY, t3, np.ones(50), epoch="ghost")
    rt, _ = st.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(rt, np.concatenate([t, t2, t3]))
    cold = ZarrStore(path)
    assert list(st._epoch_index(KEY)) == ["s1", "ghost", "s2"]
    assert st._epoch_index(KEY) == cold._epoch_index(KEY)
    assert st.coverage(KEY) == cold.coverage(KEY)


@pytest.mark.parametrize("persisted", [False, True], ids=["not-persisted", "persisted"])
def test_epoch_index_after_failed_commit_matches_disk(monkeypatch, tmp_path, persisted):
    """A commit (the epoch attrs write) fails with the index loaded, either
    before anything reached disk or after the doc was saved (a failing fsync).
    The warm index must not keep a guess: it answers what a cold reopen loads
    from disk (n 1000, or 1100 when the commit persisted)."""
    path = tmp_path / "s"
    st, t, v = _filled(path)
    assert st.has(KEY)                             # loads the index
    t2 = t[-1] + 0.5 + np.arange(100, dtype="f8") * 0.5
    real = zarr.Group.update_attributes

    def update_attributes(g, new_attributes):
        if new_attributes.get("n") == 1100:
            if persisted:
                real(g, new_attributes)
            raise OSError(5, "I/O error")
        return real(g, new_attributes)

    monkeypatch.setattr(zarr.Group, "update_attributes", update_attributes)
    with pytest.raises(OSError):
        st.append(KEY, t2, 2000.0 + np.arange(100, dtype="f8"), epoch="s1")
    monkeypatch.undo()

    cold = ZarrStore(path)
    assert st._epoch_index(KEY) == cold._epoch_index(KEY)
    assert st._epoch_index(KEY)["s1"]["n"] == (1100 if persisted else 1000)
    for w, c in zip(st.read_raw(KEY, 0.0, 1e12), cold.read_raw(KEY, 0.0, 1e12), strict=True):
        np.testing.assert_array_equal(w, c)
    assert st.coverage(KEY) == cold.coverage(KEY)
