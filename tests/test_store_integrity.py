"""Store integrity: an epoch's attr ``n`` is the single commit point (SI-1).

An append grows and writes the arrays first and commits ``n`` (with t1, cidx, ...)
in ONE attrs write last. A crash or a failed write in between leaves rows past
``n`` on disk: no reader may see them, and the next append must overwrite them
from the committed ``n`` (so retrying the same samples is idempotent). These pin
that discipline for the scalar and trace write paths, the hub's sync apply, and
every reader (coverage, read_raw, query, read_epoch, finalize_rollups).
"""

import math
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
    assert n == 1010 and ns_t == 1010 and ns_v == 1010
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
    assert eg["t"].shape[0] == 15 and eg["v"].shape[0] == 15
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
    assert eg["t"].shape[0] == 10 and eg["y"].shape[0] == 10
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
    assert _shapes(path) == (100, 100, 100)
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
    assert _shapes(tmp_path / "hub") == (200, 200, 200)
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
