"""Self-tests for the shared fault-injection helpers in tests/faults.py.

These pin the helpers' mechanics (what each one patches, how often it fires, what
it leaves untouched) against the real store/sync code paths they are meant to
drive, without pinning the store's own failure behaviour: the work packages own
those failure-mode tests. The two FlakyTransport sync tests double as pins for
behaviour that is already correct today (an interrupted sync resumes; a lost ack is
not re-sent).
"""

import time
import types

import numpy as np

from ferrodac.store import zarrstore
import pytest
import zarr
from faults import (
    FlakyTransport,
    fake_clock,
    flaky_array_setitem,
    flaky_calls,
    tear_epoch,
    zarr_epoch,
)

from ferrodac.store.sync import LocalTransport, SyncEngine
from ferrodac.store.zarrstore import ZarrStore

KEY = "sim:gauge:A/p"            # carries ':' and '/' → exercises ZarrStore._gname


def _module(name: str, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    return mod


# -- fake_clock --------------------------------------------------------------
def test_fake_clock_patches_module_time_only(monkeypatch):
    mod = _module("uses_time", time=time)            # `import time` style
    mod.now = lambda: mod.time.monotonic()
    clock = fake_clock(monkeypatch, mod)

    assert mod.now() == clock() == 1000.0          # far from 0, like a real clock
    assert clock.advance(2.5) == 1002.5
    assert mod.now() == 1002.5
    assert mod.time.monotonic_ns() == 1_002_500_000_000
    clock.set(7.0)
    assert mod.now() == 7.0
    # the shared time module is untouched: other modules/threads keep real time
    assert time.monotonic is not clock and time.monotonic() != 7.0
    assert mod.time.time is time.time and mod.time.sleep is time.sleep


def test_fake_clock_patches_from_import_and_rejects_clockless_module(monkeypatch):
    mod = _module("uses_monotonic", monotonic=time.monotonic)   # `from time import`
    mod.now = lambda: mod.monotonic()
    clock = fake_clock(monkeypatch, mod, start=5.0)
    assert mod.now() == 5.0
    clock.advance(1.0)
    assert mod.now() == 6.0

    with pytest.raises(ValueError, match="monotonic"):
        fake_clock(monkeypatch, _module("clockless", x=1))


# -- flaky_array_setitem -----------------------------------------------------
def test_flaky_array_setitem_fails_matching_paths_n_times(monkeypatch, tmp_path):
    eg = zarr.open_group(store=str(tmp_path / "z"), mode="a").require_group("src/e0")
    t = eg.create_array("t", shape=(4,), chunks=(4,), dtype="f8")
    v = eg.create_array("v", shape=(4,), chunks=(4,), dtype="f8")
    fault = flaky_array_setitem(monkeypatch, "/v", times=2)

    t[:] = [1.0, 2.0, 3.0, 4.0]                    # not a matching path → written
    for _ in range(2):
        with pytest.raises(OSError) as ei:
            v[:] = [9.0, 9.0, 9.0, 9.0]
        assert ei.value.errno == 5
    assert v[:].tolist() == [0.0] * 4              # a failed write wrote nothing
    v[:] = [5.0, 6.0, 7.0, 8.0]                    # fault spent → writes go through

    assert t[:].tolist() == [1.0, 2.0, 3.0, 4.0]
    assert v[:].tolist() == [5.0, 6.0, 7.0, 8.0]
    assert fault.raised == 2 and fault.remaining == 0
    assert fault.paths == ["src/e0/v", "src/e0/v"]


def test_flaky_array_setitem_reaches_the_store_write_path(monkeypatch, tmp_path):
    st = ZarrStore(tmp_path / "s")
    st.add_source(KEY)
    fault = flaky_array_setitem(monkeypatch, "/v", times=1)

    with pytest.raises(OSError):
        st.append(KEY, [1.0, 2.0], [1.0, 2.0], epoch="e0")
    assert fault.paths == [f"{ZarrStore._gname(KEY)}/e0/v"]


# -- zarr_epoch / tear_epoch -------------------------------------------------
def test_zarr_epoch_opens_the_store_layout(tmp_path):
    st = ZarrStore(tmp_path / "s")
    st.add_source(KEY)
    st.append(KEY, np.arange(5.0) + 100.0, np.arange(5.0), epoch="s1")

    eg = zarr_epoch(tmp_path / "s", KEY, "s1")
    assert int(eg.attrs["n"]) == 5
    assert eg["t"][:5].tolist() == [100.0, 101.0, 102.0, 103.0, 104.0]   # shape is a capacity


def test_tear_epoch_grows_arrays_without_committing(tmp_path):
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    st.append(KEY, np.arange(10.0), np.ones(10), epoch="e0")
    del st

    cap = zarrstore._capacity(10, zarrstore._CHUNK)  # arrays are grown to the chunk end
    tear_epoch(path, KEY, "e0", 5, arrays=("t",), fill=9e9)
    eg = zarr_epoch(path, KEY, "e0")                 # fresh handle: it is on disk
    assert eg["t"].shape == (cap + 5,) and eg["v"].shape == (cap,)
    assert eg["t"][cap:].tolist() == [9e9] * 5
    assert int(eg.attrs["n"]) == 10                  # n not committed

    eg = tear_epoch(path, KEY, "e0", 2, fill={"t": [7.0, 8.0], "v": [3.0, 4.0]})
    assert eg["t"].shape == (cap + 7,) and eg["v"].shape == (cap + 2,)
    assert eg["t"][cap + 5:].tolist() == [7.0, 8.0] and eg["v"][cap:].tolist() == [3.0, 4.0]
    assert int(eg.attrs["n"]) == 10


def test_tear_epoch_trace_keeps_row_width(tmp_path):
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source("rga/scan", dtype="trace")
    x = np.arange(8.0)
    for i in range(3):
        st.append_trace("rga/scan", float(i), x, np.full(8, float(i)), epoch="e0__t0")

    eg = tear_epoch(path, "rga/scan", "e0__t0", 4, arrays=("t", "y"))
    tcap = zarrstore._capacity(3, zarrstore._TCHUNK)
    ycap = zarrstore._capacity(3, 256)
    assert eg["t"].shape == (tcap + 4,) and eg["y"].shape == (ycap + 4, 8)
    assert int(eg.attrs["n"]) == 3


# -- flaky_calls -------------------------------------------------------------
class _Recorder:
    def __init__(self):
        self.got = []

    def append(self, key, value):
        self.got.append((key, value))
        return len(self.got)


def test_flaky_calls_fails_selected_matching_calls(monkeypatch):
    rec, other = _Recorder(), _Recorder()
    fault = flaky_calls(monkeypatch, rec, "append", range(3, 7),
                        match=lambda key, *a, **k: key == "gaugeA/p")
    outcomes = []
    for i in range(10):
        for key in ("gaugeA/p", "gaugeB/T"):
            try:
                rec.append(key, i)
                outcomes.append((key, i, "ok"))
            except OSError as e:
                assert e.errno == 5
                outcomes.append((key, i, "err"))

    failed = [(k, i) for k, i, o in outcomes if o == "err"]
    assert failed == [("gaugeA/p", 2), ("gaugeA/p", 3), ("gaugeA/p", 4), ("gaugeA/p", 5)]
    assert ("gaugeA/p", 2) not in rec.got           # a failed call never ran
    assert len(rec.got) == 16 and fault.calls == 10 and fault.raised == [3, 4, 5, 6]
    other.append("gaugeA/p", 0)                     # only the patched object is flaky
    assert other.got == [("gaugeA/p", 0)]


def test_flaky_calls_custom_exception(monkeypatch):
    rec = _Recorder()
    flaky_calls(monkeypatch, rec, "append", [1], exc=ConnectionError)
    with pytest.raises(ConnectionError):
        rec.append("k", 1)
    assert rec.append("k", 2) == 1


# -- FlakyTransport ----------------------------------------------------------
def _local_and_hub(tmp_path, rows=100):
    local, hub = ZarrStore(tmp_path / "local"), ZarrStore(tmp_path / "hub")
    local.add_source(KEY)
    t = 1000.0 + np.arange(rows, dtype="f8")
    local.append(KEY, t, np.sin(t), epoch="s1")
    return local, hub


def _assert_mirrors(local, hub):
    lt, lv = local.read_raw(KEY, 0.0, 1e12)
    ht, hv = hub.read_raw(KEY, 0.0, 1e12)
    assert len(np.unique(ht)) == len(ht), "duplicate timestamps on the hub"
    np.testing.assert_array_equal(ht, lt)
    np.testing.assert_array_equal(hv, lv)
    assert hub.epoch_lengths() == local.epoch_lengths()


def test_flaky_transport_rejects_unknown_mode(tmp_path):
    with pytest.raises(ValueError):
        FlakyTransport(LocalTransport(ZarrStore(tmp_path / "hub")), mode="sometimes")


def test_interrupted_sync_resumes(tmp_path):
    """Push #3 fails before reaching the hub; the next pass uploads the rest."""
    local, hub = _local_and_hub(tmp_path)
    tx = FlakyTransport(LocalTransport(hub), fail_on=3, mode="before")
    eng = SyncEngine(local, tx, chunk=20)

    with pytest.raises(ConnectionError):
        eng.sync_once()
    assert tx.failed == [3] and hub.epoch_lengths() == {(KEY, "s1"): 40}
    assert eng.sync_once() == 60
    _assert_mirrors(local, hub)


def test_lost_ack_is_not_resent(tmp_path):
    """Push #3 is applied but its ack is lost; the next pass sends only the rest."""
    local, hub = _local_and_hub(tmp_path)
    tx = FlakyTransport(LocalTransport(hub), fail_on=3, mode="after")
    eng = SyncEngine(local, tx, chunk=20)

    with pytest.raises(ConnectionError):
        eng.sync_once()
    assert tx.failed == [3] and hub.epoch_lengths() == {(KEY, "s1"): 60}
    assert eng.sync_once() == 40
    _assert_mirrors(local, hub)


def test_flaky_transport_late_apply_lands_after_state(tmp_path):
    """Mechanics of mode='late' only: the failed push is not applied, the next
    state() reports the hub WITHOUT it, and it lands right after that read."""
    local, hub = _local_and_hub(tmp_path, rows=10)
    tx = FlakyTransport(LocalTransport(hub), fail_on=1, mode="late")
    chunk = local.read_epoch(KEY, "s1", 0, 10)

    with pytest.raises(ConnectionError):
        tx.push(KEY, "s1", chunk)
    assert hub.epoch_lengths() == {}
    assert tx.state() == {}                          # read before the late apply
    assert hub.epoch_lengths() == {(KEY, "s1"): 10}  # …which then landed
    assert tx.late_errors == [] and tx.state() == {(KEY, "s1"): 10}
