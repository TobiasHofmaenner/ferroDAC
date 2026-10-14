"""The global tag catalog (tags.json) must never lose tags to a bad file.

MarkerModel.from_list parses into a fresh dict and swaps it in only at the end:
one unreadable entry no longer aborts the load after a partial prefix, a non-list
payload leaves the live catalog untouched, and unreadable entries are kept
verbatim so the next save writes them back. MainWindow quarantines an unreadable
tags.json (restoring tags.json.bak when it parses), skips the legacy migration in
that case, keeps a .partial-* copy of a partly readable file, and saves durably
(flush + fsync + atomic replace, with a once-per-session .bak after a clean load).
Exports (the app's and the control API's) take only the well-formed tags.
"""

import glob
import json
import os

import pytest

pytest.importorskip("qtpy")

from ferrodac.core.markers import Marker, MarkerModel  # noqa: E402

pytestmark = pytest.mark.ui


G1 = {"id": "a", "t": 1.0, "label": "one", "version": 1}
G2 = {"id": "b", "t": 2.0, "label": "two", "version": 1}
G3 = {"id": "c", "t": 3.0, "label": "three", "version": 1}
BAD_T = {"id": "x", "t": None}           # float(None) -> TypeError
BAD_NOID = {"t": 1}                      # no id -> marker_from_dict returns None


# -- MarkerModel.from_list ---------------------------------------------------
def test_from_list_skips_and_preserves_bad_entries(qapp):
    m = MarkerModel()
    fired = []
    m.changed.connect(lambda: fired.append(1))
    n, bad = m.from_list([G1, BAD_T, G2, "junk", BAD_NOID])
    assert n == 2
    assert bad == [BAD_T, "junk", BAD_NOID]
    assert [t.id for t in m.all()] == ["a", "b"]
    out = m.to_list()
    assert len(out) == 5
    assert [d["id"] for d in out[:2]] == ["a", "b"]
    assert out[2:] == [BAD_T, "junk", BAD_NOID]       # verbatim, after the tags
    # unreadable entries never reach the hub sync
    snap = m.snapshot()
    assert len(snap) == 2 and all(isinstance(t, Marker) for t in snap)
    qapp.processEvents()
    assert fired                                         # the swap notified


def test_from_list_non_list_leaves_catalog_intact(qapp):
    m = MarkerModel()
    m.from_list([G1, G2])
    with pytest.raises(ValueError):
        m.from_list({"a": 1})
    assert [t.id for t in m.all()] == ["a", "b"]
    assert m.from_list(None) == (0, [])                  # None = an empty catalog
    assert m.all() == []


def test_from_list_duplicate_ids_keep_newest_version(qapp):
    old = dict(G1, version=1, label="old")
    new = dict(G1, version=3, label="new")
    for data in ([old, new], [new, old]):
        m = MarkerModel()
        n, bad = m.from_list(data)
        assert (n, bad) == (1, [])
        assert m.get("a").version == 3 and m.get("a").label == "new"


def test_from_list_overflowing_entry_is_kept_as_unreadable(qapp):
    """json.load accepts Infinity and huge ints; int(inf) / float(10**400) raise
    OverflowError, which must not escape and abort the load."""
    inf_version = json.loads('{"id": "y", "t": 1.0, "version": Infinity}')
    huge_t = json.loads('{"id": "z", "t": 1' + "0" * 400 + '}')
    m = MarkerModel()
    n, bad = m.from_list([G1, inf_version, huge_t])
    assert n == 1 and bad == [inf_version, huge_t]


def test_clear_drops_unparsed_entries(qapp):
    m = MarkerModel()
    m.from_list([G1, "junk"])
    m.clear()
    assert m.to_list() == []


# -- MainWindow load/save ----------------------------------------------------
def _window(monkeypatch, d):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.ui.app import MainWindow
    monkeypatch.setattr(MainWindow, "_app_dir", lambda self: d)
    engine = Engine()
    manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
    return MainWindow(manager, engine)


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def test_truncated_tags_json_is_quarantined_not_overwritten(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    path = os.path.join(d, "tags.json")
    original = json.dumps([G1, G2])[:-7]                 # truncated mid-entry
    _write(path, original)
    w = _window(monkeypatch, d)
    try:
        assert w._tags_problem
        aside = glob.glob(path + ".corrupt-*")
        assert len(aside) == 1
        assert _read_bytes(aside[0]) == original.encode()
        # the user is told on the next event-loop turn, without blocking startup
        from qtpy.QtWidgets import QMessageBox
        qapp.processEvents()
        boxes = [b for b in w.findChildren(QMessageBox) if b.isVisible()]
        assert boxes and not boxes[0].isModal()
        assert "moved aside" in boxes[0].text()
    finally:
        w.close()                                        # flushes the catalog
    assert _read_bytes(aside[0]) == original.encode()    # quarantine untouched


def test_corrupt_tags_restores_from_bak(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    path = os.path.join(d, "tags.json")
    _write(path, "{not json")
    _write(path + ".bak", json.dumps([G1, G2]))
    w = _window(monkeypatch, d)
    try:
        assert w._tags_problem
        assert [t.id for t in w.dashboard.markers.all()] == ["a", "b"]
        assert [t.label for t in w.dashboard.markers.all()] == ["one", "two"]
    finally:
        w.close()


def test_partial_tags_json_round_trips_bad_entries(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    path = os.path.join(d, "tags.json")
    original = json.dumps([G1, G2, BAD_T, G3])
    _write(path, original)
    w = _window(monkeypatch, d)
    try:
        assert len(w.dashboard.markers.all()) == 3
        assert "3 loaded, 1 unreadable" in w._tags_problem
        partial = glob.glob(path + ".partial-*")
        assert len(partial) == 1 and _read_bytes(partial[0]) == original.encode()
        w._save_global_tags()
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert len(saved) == 4
        assert BAD_T in saved                            # written back verbatim
    finally:
        w.close()


def test_corrupt_tags_skips_legacy_migration(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    _write(os.path.join(d, "tags.json"), "[{\"id\": \"a\", ")
    _write(os.path.join(d, "session.json"),
           json.dumps({"layout": {"markers": [G1, G2]}}))
    w = _window(monkeypatch, d)
    try:
        assert w.dashboard.markers.all() == []           # legacy markers NOT lifted
        assert w._tags_problem
    finally:
        w.close()


def test_save_global_tags_fsyncs(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    w = _window(monkeypatch, d)
    try:
        calls = []
        real = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
        w.dashboard.markers.add(5.0, label="durable")
        w._save_global_tags()
        assert calls
        with open(os.path.join(d, "tags.json"), encoding="utf-8") as fh:
            assert [e["label"] for e in json.load(fh)] == ["durable"]
    finally:
        w.close()


def test_first_save_after_clean_load_keeps_a_bak(qapp, monkeypatch, tmp_path):
    d = str(tmp_path)
    path = os.path.join(d, "tags.json")
    original = json.dumps([G1])
    _write(path, original)
    w = _window(monkeypatch, d)
    try:
        assert w._tags_problem is None
        w.dashboard.markers.add(5.0, label="new")
        w._save_global_tags()
        assert _read_bytes(path + ".bak") == original.encode()   # pre-session state
        w.dashboard.markers.add(6.0, label="newer")
        w._save_global_tags()
        assert _read_bytes(path + ".bak") == original.encode()   # once per session
        with open(path, encoding="utf-8") as fh:
            assert len(json.load(fh)) == 3
    finally:
        w.close()


# -- control-API export ------------------------------------------------------
def test_export_verbs_tolerate_unreadable_tags(control_surface, tmp_path):
    """export.csv / export.window take well-formed tags only: an unreadable entry
    kept from tags.json (it persists across sessions) must not break the export."""
    from ferrodac.core.reading import Reading
    from ferrodac.ui.workspace import SourcePort

    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")
    w.dashboard._sources["dev/x"] = SourcePort(
        "dev/x", "X", "float", "µV", "Dev", "device")
    w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
    w.dashboard.markers.from_list(
        [{"id": "a", "t": 1005.0, "label": "ok"}, {"id": "x", "t": None}, "junk"])

    out = s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0}, scope="read")
    assert out["csv"].startswith("time_iso,time_epoch_s,")
    dest = str(tmp_path / "bundle")
    out2 = s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0, "dest": dest},
                      scope="control")
    assert out2["dest"] == dest
    assert len(w.dashboard.markers.to_list()) == 3      # the bad entries are still kept
