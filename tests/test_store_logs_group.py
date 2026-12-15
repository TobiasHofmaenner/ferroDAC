"""The store's reserved top-level group ``logs`` (DESIGN §8.2, the 1.4.1 backup
floor; R0 item 10): a later release keeps its store logs there, so a bench rolled
back to this version must not list it as a source or sweep it like one — no
phantom "logs" channel, nothing uploaded from it. Qt-free."""
import numpy as np

from ferrodac.store import ZarrStore


def _store_with_logs(tmp_path):
    """A store holding one real source, the devices group, and a ``logs`` group
    whose shape is as source-like as it gets: written through the source API
    (key, epochs, committed rows), plus nested groups of its own."""
    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/p", name="Pressure", unit="mbar")
    st.append("dev/p", np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]), epoch="e0")
    st.put_device("dev", {"name": "Gauge"})
    st.add_source("logs", name="logs")                    # group name "logs"
    st.append("logs", np.array([1.0, 2.0]), np.array([7.0, 8.0]), epoch="e1")
    st.root["logs"]["e1"]["t"][:2] = np.array([2.0, 1.0])  # a step a scan would flag
    st.root["logs"].require_group("tags").require_group("seg-000001")
    return st


def test_a_logs_group_is_no_source_and_no_sweep_sees_it(tmp_path):
    st = _store_with_logs(tmp_path)
    assert st.sources() == ["dev/p"]
    assert set(st.epoch_lengths()) == {("dev/p", "e0")}
    assert set(st.syncable_epoch_lengths()) == {("dev/p", "e0")}   # nothing uploaded
    assert all(key != "logs" for key, _ep in st.dirty_epochs())
    assert ("dev/p", "e0") in st.dirty_epochs()                    # the real one is
    assert st.scan_nonmonotonic() == 0                   # its backward step: not seen
    assert "nonmono" not in st.root["logs"]["e1"].attrs


def test_a_reopened_store_skips_logs_too(tmp_path):
    """A fresh process (a rolled-back bench starting) builds its catalog and its
    epoch map from disk: ``logs`` stays out of both, and its bytes stay as written."""
    _store_with_logs(tmp_path)
    st = ZarrStore(str(tmp_path / "s.zarr"))
    assert st.sources() == ["dev/p"]
    assert set(st.epoch_lengths()) == {("dev/p", "e0")}
    assert st.root["logs"]["e1"].attrs["n"] == 2                   # untouched
    assert "tags" in st.root["logs"]
