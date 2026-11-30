"""Per-source name, unit and dtype in the durable store, and units over time.

The StoreWriter persists each source's declared name, unit and dtype (not the
bare key, no unit and a collapsed "scalar"), keeps the stored name and unit
current, and every unit change is change-logged through the device provenance
path (field ``unit:<source id>``). The export reads the unit each sample was
taken in from that change-log: a unit change inside the window exports two
labelled spans, and old data keeps its old unit after the source switched.
"""
import csv
import json
import os
import types

import numpy as np
import pytest

from ferrodac.core.reading import Reading
from ferrodac.core.trace import Trace
from ferrodac.core.uncertainty import Rel
from ferrodac.store import ZarrStore, export_window
from ferrodac.store.writer import StoreWriter

BASE = 1_700_000_000.0


def _store(tmp_path):
    return ZarrStore(os.path.join(str(tmp_path), "s.zarr"))


def _read(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.reader(fh))


# -- the writer persists name, unit and dtype ----------------------------------
def test_writer_persists_declared_name_unit_and_dtype(tmp_path):
    st = _store(tmp_path)
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    w.set_source_meta({
        "g1/p": {"name": "Pressure", "unit": "mbar", "dtype": "float"},
        "g1/ok": {"name": "Interlock", "unit": "", "dtype": "bool"},
        "q1/spec": {"name": "Mass spectrum", "unit": "A", "dtype": "waveform"},
    })
    w.feed([Reading("g1", "p", BASE, 1e-6), Reading("g1", "ok", BASE, 1.0),
            Reading("q1", "spec", BASE, Trace(x=np.arange(4.0), y=np.ones(4)))])

    assert st.source_meta("g1/p") == ("Pressure", "mbar", "scalar")   # float → "scalar"
    assert st.source_meta("g1/ok") == ("Interlock", "", "bool")        # not collapsed
    # a scan-shaped source is stored "trace" whatever it declares (replay reads it so)
    assert st.source_meta("q1/spec") == ("Mass spectrum", "A", "trace")
    assert st.source_dtype("g1/ok") == "bool"


def test_writer_without_a_declaration_keeps_the_key_defaults(tmp_path):
    st = _store(tmp_path)
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    w.feed([Reading("ui", "slider", BASE, 0.5)])
    assert st.source_meta("ui/slider") == ("ui/slider", "", "scalar")


def test_writer_refreshes_stale_name_and_unit_of_an_existing_source(tmp_path):
    """A source a previous launch stored as (key, no unit) gets its declared name
    and unit at the first flush of this launch; its stored dtype is kept."""
    st = _store(tmp_path)
    st.add_source("g1/p", name="g1/p")                   # what the old writer stored
    st.append("g1/p", [BASE], [1.0], epoch="s0")
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    w.set_source_meta({"g1/p": {"name": "Pressure", "unit": "Torr", "dtype": "bool"}})
    w.feed([Reading("g1", "p", BASE + 10, 2.0)])
    assert st.source_meta("g1/p") == ("Pressure", "Torr", "scalar")


def test_writer_keeps_the_stored_unit_current(tmp_path):
    """A declaration that arrives after the first flush, and a later unit change,
    reach the stored source at its next flush."""
    st = _store(tmp_path)
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    w.feed([Reading("g1", "p", BASE, 1.0)])               # no declaration yet
    assert st.source_meta("g1/p") == ("g1/p", "", "scalar")
    w.set_source_meta({"g1/p": {"name": "P", "unit": "Torr", "dtype": "float"}})
    w.feed([Reading("g1", "p", BASE + 1, 1.0)])
    assert st.source_meta("g1/p") == ("P", "Torr", "scalar")
    w.set_source_meta({"g1/p": {"name": "P", "unit": "mbar", "dtype": "float"}})
    w.feed([Reading("g1", "p", BASE + 2, 1.0)])
    assert st.source_meta("g1/p") == ("P", "mbar", "scalar")


def test_set_source_meta_refreshes_name_and_unit_only(tmp_path):
    st = _store(tmp_path)
    st.add_source("g1/p", name="g1/p", dtype="scalar")
    st.set_source_meta("g1/p", name="P", unit="Torr")
    assert st.source_meta("g1/p") == ("P", "Torr", "scalar")
    st.set_source_meta("g1/p", unit="mbar")              # None leaves the name
    assert st.source_meta("g1/p") == ("P", "mbar", "scalar")
    with pytest.raises(KeyError):
        st.set_source_meta("nope/x", name="X")


# -- the unit change-log rides the device provenance path ------------------------
def test_push_device_records_carries_each_sources_unit_and_declaration():
    import ferrodac.ui.app as appmod
    from ferrodac.core.device import DeviceDescriptor, Interface, Source

    d = DeviceDescriptor(
        instance_id="tpg:COM3", driver="tpg256a", name="TPG 256A",
        interface=Interface(kind="rs232"), uuid="u-1",
        sources=[Source(id="ch1", name="CH1 Pirani", unit="Torr"),
                 Source(id="ok", name="Interlock", dtype="bool")])
    got = {}
    writer = types.SimpleNamespace(
        set_device_records=lambda recs: got.__setitem__("recs", recs),
        set_source_meta=lambda meta: got.__setitem__("meta", meta))
    fake = types.SimpleNamespace(
        store_writer=writer,
        _device_meta=lambda: types.SimpleNamespace(get=lambda key: {}),
        manager=types.SimpleNamespace(active_descriptors=lambda: [d]))
    appmod.MainWindow._push_device_records(fake)

    rec = got["recs"]["u-1"]
    assert rec["unit:ch1"] == "Torr" and rec["unit:ok"] == ""   # change-logged fields
    assert got["meta"] == {
        "u-1/ch1": {"name": "CH1 Pirani", "unit": "Torr", "dtype": "float"},
        "u-1/ok": {"name": "Interlock", "unit": "", "dtype": "bool"},
    }


def _record_unit_change(st, values_torr=5, values_mbar=5):
    """g1/p recorded in Torr at BASE.., then switched to mbar: the change is
    logged through the device record, as the app pushes it."""
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    w.set_device_records({"g1": {"device_id": "g1", "name": "Gauge", "unit:p": "Torr"}})
    w.feed([Reading("g1", "p", BASE + i, 1.0 + i) for i in range(values_torr)])
    w.set_device_records({"g1": {"device_id": "g1", "name": "Gauge", "unit:p": "mbar"}})
    w.feed([Reading("g1", "p", BASE + values_torr + i, 100.0 + i)
            for i in range(values_mbar)])
    return w


def test_writer_change_logs_the_unit_at_its_data_time(tmp_path):
    st = _store(tmp_path)
    _record_unit_change(st)
    assert st.device_meta_history("g1", "unit:p") == [(BASE, "Torr"), (BASE + 5, "mbar")]


# -- the export reads the unit each sample was taken in --------------------------
def test_export_unit_change_mid_session_exports_two_labelled_spans(tmp_path):
    st = _store(tmp_path)
    _record_unit_change(st)
    sources = {"g1/p": {"name": "P", "unit": "mbar", "dtype": "float"}}   # live unit
    dest = os.path.join(str(tmp_path), "out")
    man = export_window(dest, sources, st, BASE - 1, BASE + 20, store=st)

    rows = _read(os.path.join(dest, "data.csv"))
    head = rows[0]
    assert "P [Torr]" in head and "P [mbar]" in head
    it, im = head.index("P [Torr]"), head.index("P [mbar]")
    for r in rows[1:]:
        t = float(r[1])
        if t < BASE + 5:
            assert r[it] != "" and r[im] == "", r          # Torr span
        else:
            assert r[it] == "" and r[im] != "", r          # mbar span
    assert len(rows) - 1 == 10                             # every sample, once

    entries = [s for s in man["sources"] if s["key"] == "g1/p"]
    assert [(e["unit"], e["column"], e["samples"]) for e in entries] == [
        ("Torr", "P [Torr]", 5), ("mbar", "P [mbar]", 5)]
    assert entries[0]["spans"] == [[BASE, BASE + 4]]
    assert entries[1]["spans"] == [[BASE + 5, BASE + 9]]
    saved = json.load(open(os.path.join(dest, "manifest.json"), encoding="utf-8"))
    assert saved["sources"] == man["sources"]


def test_export_labels_old_data_with_the_unit_it_was_taken_in(tmp_path):
    """Last month's Torr data exported after the gauge switched to mbar is
    labelled Torr, not with the live unit."""
    st = _store(tmp_path)
    _record_unit_change(st)
    sources = {"g1/p": {"name": "P", "unit": "mbar", "dtype": "float"}}
    dest = os.path.join(str(tmp_path), "out")
    man = export_window(dest, sources, st, BASE, BASE + 4, store=st)
    head = _read(os.path.join(dest, "data.csv"))[0]
    assert "P [Torr]" in head and "P [mbar]" not in head
    (entry,) = man["sources"]
    assert entry["unit"] == "Torr" and "spans" not in entry      # one unit: no split


def test_export_uncertainty_column_follows_the_unit_span(tmp_path):
    st = _store(tmp_path)
    _record_unit_change(st)
    model = Rel(0.1)
    st.emit_device_meta("g1", BASE, "uncertainty:p", model.to_dict())
    sources = {"g1/p": {"name": "P", "unit": "mbar", "dtype": "float"}}
    dest = os.path.join(str(tmp_path), "out")
    export_window(dest, sources, st, BASE - 1, BASE + 20, store=st)
    rows = _read(os.path.join(dest, "data.csv"))
    head = rows[0]
    assert "u(P) [Torr]" in head and "u(P) [mbar]" in head
    iu, im = head.index("u(P) [mbar]"), head.index("P [mbar]")
    late = [r for r in rows[1:] if float(r[1]) >= BASE + 5]
    assert late and all(float(r[iu]) == pytest.approx(0.1 * float(r[im])) for r in late)


def test_export_trace_unit_change_splits_the_scan_file(tmp_path):
    st = _store(tmp_path)
    w = StoreWriter(st, chunk=1, flush_interval=0.0)
    ax = np.arange(4.0)
    w.set_device_records({"q1": {"device_id": "q1", "unit:spec": "A"}})
    w.feed([Reading("q1", "spec", BASE + i, Trace(x=ax, y=np.ones(4))) for i in range(3)])
    w.set_device_records({"q1": {"device_id": "q1", "unit:spec": "mbar"}})
    w.feed([Reading("q1", "spec", BASE + 3 + i, Trace(x=ax, y=np.ones(4)))
            for i in range(2)])
    sources = {"q1/spec": {"name": "Spectrum", "unit": "mbar", "dtype": "trace"}}
    dest = os.path.join(str(tmp_path), "out")
    man = export_window(dest, sources, st, BASE - 1, BASE + 20, store=st)
    entries = [(s["unit"], s["scans"]) for s in man["sources"] if s["key"] == "q1/spec"]
    assert entries == [("A", 3), ("mbar", 2)]
    for s in man["sources"]:
        assert len(_read(os.path.join(dest, s["file"]))) - 1 == s["scans"]
