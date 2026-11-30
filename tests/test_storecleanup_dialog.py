"""The 'Manage data storage' dialog: lists every source with its span, epoch count
and size; a delete at the chosen age removes only epochs that ended before the
cutoff, overlap no recorded span and are not being written; it confirms first.
"""

import time
from types import SimpleNamespace

import numpy as np
import pytest
from qtpy.QtWidgets import QMessageBox

from ferrodac.store import StoreWriter, ZarrStore
from ferrodac.ui.storecleanup import StoreCleanupDialog

pytestmark = pytest.mark.ui
DAY = 86400.0


def _fill(store, key, old_t0):
    """One 40-day-old epoch starting at ``old_t0`` and one hour-old epoch."""
    store.add_source(key, name=key.upper())
    store.append(key, old_t0 + np.arange(100.0), np.ones(100), epoch="e-old")
    store.append(key, time.time() - 3600 + np.arange(10.0), np.ones(10), epoch="e-new")


@pytest.fixture
def world(tmp_path, monkeypatch):
    st = ZarrStore(str(tmp_path / "s.zarr"))
    now = time.time()
    _fill(st, "a/p", now - 40 * DAY)
    _fill(st, "b/q", now - 50 * DAY)
    w = StoreWriter(st)
    answers = {"question": QMessageBox.StandardButton.Yes, "asked": []}
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: (answers["asked"].append(a[2]),
                                                      answers["question"])[1]))
    monkeypatch.setattr(QMessageBox, "information",
                        staticmethod(lambda *a, **k: answers["asked"].append(a[2])))
    # a recording inside b's old epoch pins it; nothing pins a's
    protected = lambda: [(now - 50 * DAY + 20, now - 50 * DAY + 30)]  # noqa: E731
    yield SimpleNamespace(store=st, writer=w, now=now, answers=answers, protected=protected)
    w.stop()


def test_lists_sources_and_deletes_only_unprotected_old_epochs(qapp, world):
    dlg = StoreCleanupDialog(world.store, world.writer, {"a/p": "Gauge A"}, world.protected)
    assert dlg._table.rowCount() == 2
    assert dlg._table.item(0, 0).text() == "B/Q"            # sorted by label
    assert dlg._table.item(1, 0).text() == "Gauge A"
    assert dlg._table.item(0, 2).text() == "2"
    assert "free on disk" in dlg._summary.text()

    dlg._age.setCurrentIndex(3)                              # older than 30 days
    dlg._delete_all()
    assert "Delete 1 epoch(s)" in world.answers["asked"][-1]
    assert "1 older epoch(s) stay" in world.answers["asked"][-1]
    assert [s.epoch for s in world.store.epoch_spans("a/p")] == ["e-new"]
    assert [s.epoch for s in world.store.epoch_spans("b/q")] == ["e-old", "e-new"]
    assert "freed" in dlg._summary.text()


def test_delete_is_refused_when_the_user_says_no_and_reports_nothing_to_delete(qapp, world):
    dlg = StoreCleanupDialog(world.store, world.writer, {}, world.protected)
    world.answers["question"] = QMessageBox.StandardButton.No
    dlg._age.setCurrentIndex(3)
    dlg._delete_all()
    assert [s.epoch for s in world.store.epoch_spans("a/p")] == ["e-old", "e-new"]

    row = next(r for r in range(dlg._table.rowCount()) if dlg._table.item(r, 0).text() == "B/Q")
    dlg._table.selectRow(row)                                # B/Q: its old epoch is pinned
    dlg._delete_selected()
    assert "No epochs match" in world.answers["asked"][-1]
    assert "1 older epoch(s) are kept" in world.answers["asked"][-1]
    assert [s.epoch for s in world.store.epoch_spans("b/q")] == ["e-old", "e-new"]


def test_live_epochs_are_never_offered(qapp, world):
    # a writer with pending data for a/p's current epoch makes that epoch live
    from ferrodac.core.reading import Reading
    world.writer.feed([Reading("a", "p", time.time(), 1.0)])
    assert world.writer.flush_all() == []
    live = {ep for k, ep in world.writer.live_epochs() if k == "a/p"}
    assert live
    dlg = StoreCleanupDialog(world.store, world.writer, {}, lambda: [])
    dlg._age.setCurrentIndex(0)                              # "Everything"
    todo, kept = dlg._plan("a/p")
    assert live.isdisjoint({s.epoch for s in todo}) and kept >= 1
