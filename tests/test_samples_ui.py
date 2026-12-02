"""Samples in the UI (DESIGN §18.2): the current-sample chooser, stamping through it,
the Events filter's Sample axis names, the navigator Samples section, the sample
dialog and the load-problem notice. The sample.* verbs: test_appcontrol_verbs_samples.py."""

import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _spans(w):
    from ferrodac.core.samples import sample_spans
    return sample_spans(w.dashboard.markers)


def _sample_refs(m):
    from ferrodac.core.tag import REF_SAMPLE, ref_ids
    return ref_ids(m, REF_SAMPLE)


def _nav_rows(w):
    """(text, payload) of the navigator's Samples rows."""
    from qtpy.QtCore import Qt
    sit = w.navigator._active_section("Samples")
    assert sit is not None
    return [(sit.child(k).text(0), sit.child(k).data(0, Qt.ItemDataRole.UserRole))
            for k in range(sit.childCount())]


# -- the chooser ----------------------------------------------------------------------
def test_chooser_opens_and_closes_sample_spans(qapp, make_window):
    w = make_window()
    a = w.samples.create("Wafer A")
    b = w.samples.create("Wafer B")
    ch = w.sample_chooser
    assert ch.combo.itemText(0) == "none"
    assert [ch.combo.itemText(i) for i in range(ch.combo.count())] == \
        ["none", "Wafer A", "Wafer B"]

    ch.combo.activated.emit(ch.combo.findData(a.id))       # the user picks A
    (span_a,) = _spans(w)
    assert span_a.kind == "sample" and span_a.label == "Wafer A"
    assert _sample_refs(span_a) == [a.id] and span_a.t_end is None
    assert ch.current() == a.id and w.current_sample() == a.id
    assert ch.combo.currentData() == a.id

    time.sleep(0.002)
    ch.choose(b.id)                                          # switch: A ends, B opens
    span_a2, span_b = _spans(w)
    assert span_a2.id == span_a.id and span_a2.t_end is not None
    assert span_b.label == "Wafer B" and _sample_refs(span_b) == [b.id]
    assert span_b.t_end is None and span_b.t >= span_a2.t_end
    assert w.current_sample() == b.id

    n = len(_spans(w))
    ch.choose(b.id)                                          # already current: no churn
    assert len(_spans(w)) == n

    ch.combo.activated.emit(0)                               # "none"
    assert all(m.t_end is not None for m in _spans(w))
    assert w.current_sample() is None and ch.combo.currentIndex() == 0


def test_new_tag_carries_the_current_sample(qapp, make_window):
    w = make_window()
    a = w.samples.create("Die 3")
    markers = w.dashboard.markers
    before = markers.get(markers.add(time.time(), "before"))
    assert before is not None and _sample_refs(before) == []
    w.sample_chooser.choose(a.id)
    time.sleep(0.002)
    tag = markers.get(markers.add(time.time(), "during"))
    assert tag is not None and _sample_refs(tag) == [a.id]


def test_tag_in_the_past_gets_the_sample_whose_span_covered_it(qapp, make_window):
    from ferrodac.ui.samples import set_current
    w = make_window()
    markers, store = w.dashboard.markers, w.samples
    a, b = store.create("A"), store.create("B")
    t0 = time.time() - 1000
    set_current(markers, store, a.id, t0)
    set_current(markers, store, b.id, t0 + 100)
    in_a = markers.get(markers.add(t0 + 50, "in A"))
    in_b = markers.get(markers.add(t0 + 500, "in B"))
    before = markers.get(markers.add(t0 - 10, "before any"))
    assert in_a is not None and _sample_refs(in_a) == [a.id]
    assert in_b is not None and _sample_refs(in_b) == [b.id]
    assert before is not None and _sample_refs(before) == []


def test_deleting_the_current_sample_unmounts_it(qapp, make_window):
    w = make_window()
    a = w.samples.create("Doomed")
    w.sample_chooser.choose(a.id)
    assert w.current_sample() == a.id
    w.samples.remove(a.id)
    assert w.current_sample() is None
    assert all(m.t_end is not None for m in _spans(w))       # the span was closed
    assert _process_until(qapp, lambda: w.sample_chooser.current() is None)
    assert w.sample_chooser.combo.currentData() == ""
    assert w.sample_chooser.combo.count() == 1               # only "none" is left


def test_spans_carry_this_machines_origin_and_ignore_a_peers(qapp, make_window):
    """The current sample is per machine: the chooser's span carries this machine's
    origin id, and a peer's open span is neither this machine's current sample nor
    closed by its chooser."""
    w = make_window()
    markers, store = w.dashboard.markers, w.samples
    mine = store.origin_id
    assert mine.startswith("ferrodac@")
    a, x = store.create("Mine"), store.create("Theirs")
    peer = markers.add(time.time() - 100, "Theirs", kind="sample",
                       refs=[f"sample:{x.id}"], origin_id="ferrodac@peer")
    assert w.current_sample() is None and w.sample_chooser.current() is None
    w.sample_chooser.choose(a.id)
    (own,) = [m for m in _spans(w) if m.id != peer]
    assert own.origin_id == mine and w.current_sample() == a.id
    assert markers.get(markers.add(time.time(), "n")).refs == [f"sample:{a.id}"]
    w.sample_chooser.combo.activated.emit(0)                 # "none"
    assert markers.get(peer).t_end is None and own.t_end is not None


def test_a_peers_tombstone_closes_only_this_machines_own_span(qapp, make_window):
    """A sample deleted elsewhere unmounts it here only when this machine's OWN
    span holds it (one writer per span); a legacy span without an origin is left
    to the deleting machine, whose close arrives through tag sync."""
    from ferrodac.core.samples import Sample
    from ferrodac.ui.samples import set_current
    w = make_window()
    markers, store = w.dashboard.markers, w.samples
    a = store.create("A")
    set_current(markers, store, a.id, time.time() - 10)
    (own,) = _spans(w)
    peer_tomb = Sample(a.id, "A", version=store.raw(a.id).version + 1, deleted=True,
                       origin_id="ferrodac@peer")
    assert store.upsert(peer_tomb)
    assert markers.get(own.id).t_end is not None             # own span: closed here
    b = store.create("B")
    legacy = markers.add(time.time() - 5, "B", kind="sample", refs=[f"sample:{b.id}"])
    assert w.current_sample() == b.id
    store.upsert(Sample(b.id, "B", version=store.raw(b.id).version + 1, deleted=True,
                        origin_id="ferrodac@peer"))
    assert markers.get(legacy).t_end is None                 # a peer's delete: left alone
    c = store.create("C")
    legacy_c = markers.add(time.time() - 1, "C", kind="sample", refs=[f"sample:{c.id}"])
    store.remove(c.id)                                       # deleted HERE: closed
    assert markers.get(legacy_c).t_end is not None


def test_set_current_refuses_a_sample_that_is_not_live(qapp, make_window):
    from ferrodac.ui.samples import set_current
    w = make_window()
    with pytest.raises(ValueError):
        set_current(w.dashboard.markers, w.samples, "nope")


# -- the Events filter: Sample axis ---------------------------------------------------
def test_events_filter_lists_sample_names_and_no_sample(qapp, make_window):
    w = make_window()
    w.show()
    markers, store = w.dashboard.markers, w.samples
    a = store.create("Sapphire W1")
    markers.add(time.time() - 5, "plain")                    # no sample
    w.sample_chooser.choose(a.id)
    time.sleep(0.002)
    markers.add(time.time(), "on W1")
    p = w.events_panel
    assert _process_until(qapp, lambda: p._axis_box.count() > 0)   # Filters built
    p._axis_box.setCurrentIndex(p._axis_box.findData("sample"))

    def texts():
        return {v: cb.text() for v, cb in p._filter_rows.items()}
    assert _process_until(qapp, lambda: set(texts()) == {a.id, "(none)"})
    assert texts()[a.id].startswith("Sapphire W1")
    assert texts()["(none)"].startswith("No sample")

    store.update(a.id, name="Sapphire W1b")                  # a rename refreshes the list
    assert _process_until(qapp, lambda: texts().get(a.id, "").startswith("Sapphire W1b"))
    store.remove(a.id)                                       # a dangling ref stays named
    assert _process_until(
        qapp, lambda: texts().get(a.id, "").startswith("(deleted sample)"))
    # the device axis is unchanged: the provider still maps origin ids to devices
    assert w._tag_device_names("device") == {
        d.data_id: d.name for d in w.manager.active_devices()}
    assert w._tag_device_names("label") == {}


# -- the navigator Samples section ----------------------------------------------------
def test_navigator_lists_samples_and_marks_the_current_one(qapp, make_window):
    w = make_window()
    store = w.samples
    a = store.create("Wafer", description="2-inch sapphire")
    d = store.create("Die 7", parents=[a.id])
    assert "Samples" in w.navigator.SECTIONS
    assert _process_until(qapp, lambda: len(_nav_rows(w)) == 2)
    rows = dict((pay["id"], (text, pay)) for text, pay in _nav_rows(w))
    assert rows[a.id][0] == "Wafer" and rows[d.id][0] == "Die 7"
    sit = w.navigator._active_section("Samples")
    tips = {sit.child(k).text(0): sit.child(k).toolTip(0) for k in range(sit.childCount())}
    assert "2-inch sapphire" in tips["Wafer"] and "gave: Die 7" in tips["Wafer"]
    assert "from: Wafer" in tips["Die 7"]

    labels = [lbl for lbl, _cb in w.navigator._actions_for(rows[d.id][1])]
    assert labels == ["◉ Make current", "✎ Edit…", "✕ Delete"]
    dict(w.navigator._actions_for(rows[d.id][1]))["◉ Make current"]()
    assert w.current_sample() == d.id
    assert _process_until(qapp, lambda: any(
        t == "● Die 7  (current)" and p["current"] for t, p in _nav_rows(w)))
    cur = next(p for _t, p in _nav_rows(w) if p["current"])
    dict(w.navigator._actions_for(cur))["○ Unmount"]()
    assert w.current_sample() is None

    adder = w.navigator._actions_for({"t": "section", "name": "Samples"})
    assert [lbl for lbl, _cb in adder] == ["＋ Add sample…"]


def test_navigator_remove_confirms_then_tombstones(qapp, make_window, monkeypatch):
    w = make_window()
    a = w.samples.create("Old")
    answers = []
    monkeypatch.setattr(w, "_confirm", lambda text: answers.append(text) or False)
    w._navigator_edit("remove_sample", {"id": a.id})
    assert w.samples.get(a.id) is not None and "Old" in answers[0]
    monkeypatch.setattr(w, "_confirm", lambda text: True)
    w._navigator_edit("remove_sample", {"id": a.id})
    assert w.samples.get(a.id) is None
    assert _process_until(qapp, lambda: _nav_rows(w) == [])


# -- the sample dialog ----------------------------------------------------------------
def test_dialog_refuses_a_lineage_cycle_inline(qapp):
    from qtpy.QtWidgets import QDialogButtonBox

    from ferrodac.core.samples import SampleStore
    from ferrodac.ui.samples import SampleDialog
    store = SampleStore()
    a = store.create("A")
    b = store.create("B", parents=[a.id])
    dlg = SampleDialog(store, a.id)
    ok = dlg._buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert ok is not None and ok.isEnabled() and dlg.message() == ""
    dlg.set_parents([b.id])                                  # B came from A: circular
    assert "circular" in dlg.message() and not ok.isEnabled()
    dlg.accept()
    assert dlg.result() == 0 and store.get(a.id).parents == []
    dlg.set_parents([])
    assert dlg.message() == "" and ok.isEnabled()
    dlg.deleteLater()


def test_dialog_creates_and_edits_a_sample(qapp):
    from ferrodac.core.samples import SampleStore
    from ferrodac.ui.samples import SampleDialog
    store = SampleStore()
    parent = store.create("Wafer")
    dlg = SampleDialog(store)
    dlg._name.setText("  Die 1 ")
    dlg._desc.setPlainText("diced")
    dlg.set_parents([parent.id])
    dlg._add_field("thickness", "430 um")
    dlg._add_field("", "dropped")                            # an empty key is dropped
    dlg.accept()
    s = store.get(dlg.sample_id)
    assert s is not None and s.name == "Die 1" and s.description == "diced"
    assert s.parents == [parent.id] and s.fields == {"thickness": "430 um"}
    dlg.deleteLater()

    edit = SampleDialog(store, s.id)
    assert edit.parents() == [parent.id] and edit.fields() == {"thickness": "430 um"}
    edit._name.setText("Die 1b")
    edit.set_parents([])
    edit.accept()
    s2 = store.get(s.id)
    assert s2 is not None and s2.name == "Die 1b" and s2.parents == []
    edit.deleteLater()

    empty = SampleDialog(store)                              # no name: OK stays greyed
    empty.accept()
    assert empty.sample_id is None and empty.result() == 0
    empty.deleteLater()


# -- the load-problem notice ----------------------------------------------------------
def test_unreadable_samples_json_is_reported(qapp, make_window, tmp_path):
    app_dir = tmp_path / "lab"
    app_dir.mkdir()
    (app_dir / "samples.json").write_text("{not json", encoding="utf-8")
    w = make_window(app_dir=app_dir)
    assert w._samples_problem and "Sample catalog" in w._samples_problem
    clean = make_window()
    assert clean._samples_problem is None
