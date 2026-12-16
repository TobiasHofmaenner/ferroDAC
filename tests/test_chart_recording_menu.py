"""*Add recording at <time>…* (user request #17, 2026-12-14): wherever a view offers
*Add tag at <time>…* — a time chart, a waterfall, the Timeline's ribbon and
previews, an event card — it also offers a recording that starts at the clicked
moment and ends a tenth of the view's visible time later, clamped to now. OK makes
an ORDINARY recording: the closed REC marker ● Record / ■ Stop leave, filed,
stamped and published the same way, exported as a run bundle. A moment at or after
now (or within its last instant) is refused with the reason, never a zero-length
or a future recording; and the tag dialog never yields an open recording."""

import os
import time
from types import SimpleNamespace

import pytest
from qtpy.QtCore import QDateTime
from qtpy.QtWidgets import QDialog, QLabel

from ferrodac.core.recording import (DEFAULT_VISIBLE_S, NOT_YET, OPEN_COMMENT, TOO_CLOSE,
                                     RecordingController, past_span)
from ferrodac.core.tag import RECORDING
from ferrodac.ui._common import clock_text, recording_entry
from ferrodac.ui.docks import _MarkerDialog


def _labels(widget) -> list:
    return [lab.text() for lab in widget.findChildren(QLabel)]


def _process_until(qapp, cond, timeout=10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


# -- the rule: start at the click, +10 % of the visible span, clamped to now --------
def test_span_is_a_tenth_of_the_visible_time_clamped_to_now():
    now = 1_700_000_000.0
    assert past_span(now - 3600, 600.0, now) == (now - 3600, now - 3540, "")
    assert past_span(now - 3600, 20.0, now) == (now - 3600, now - 3598, "")   # zoomed in
    t0, t1, why = past_span(now - 30, 600.0, now)        # +60 s would pass now
    assert (t0, t1, why) == (now - 30, now, "")
    assert past_span(now + 5, 600.0, now) == (now + 5, now + 5, NOT_YET)        # future
    assert past_span(now, 600.0, now) == (now, now, NOT_YET)                    # now itself
    # the last instant: less than 1 % of the visible time (6 s of 10 min) is left
    assert past_span(now - 3, 600.0, now) == (now - 3, now - 3, TOO_CLOSE)
    assert past_span(now - 3, 60.0, now) == (now - 3, now, "")    # 3 s is 5 % of 1 min
    for unknown in (None, 0, -5, float("nan"), float("inf"), "x"):
        assert past_span(now - 3600, unknown, now)[1] == now - 3600 + DEFAULT_VISIBLE_S / 10


def test_menu_entry_says_why_it_is_off_at_now_or_later():
    now = time.time()
    text, enabled, tip = recording_entry(now - 3600, 600.0, now)
    assert text == f"Add recording at {clock_text(now - 3600)}…" and enabled and tip
    text, enabled, tip = recording_entry(now + 60, 600.0, now)
    assert text == f"Add recording at {clock_text(now + 60)}: not recorded yet"
    assert not enabled and "● Record" in tip
    text, enabled, _tip = recording_entry(now - 1, 600.0, now)
    assert text.endswith(": too close to now") and not enabled


# -- the controller: an ordinary closed recording, finalised like a Stop ------------
class _Markers:
    """The MarkerModel calls the controller makes, recorded."""

    def __init__(self):
        self.m: dict = {}
        self.adds: list = []

    def add(self, t, **kw):
        mid = f"m{len(self.m) + 1}"
        self.adds.append((t, kw))
        self.m[mid] = SimpleNamespace(id=mid, t=t, kind=kw.get("kind"),
                                      label=kw.get("label", ""),
                                      comment=kw.get("comment", ""),
                                      t_end=kw.get("t_end"), run_dir=None)
        return mid

    def get(self, mid):
        return self.m.get(mid)

    def update(self, mid, **kw):
        for k, v in kw.items():
            setattr(self.m[mid], k, v)

    def all(self):
        return list(self.m.values())


def _controller(markers, exports, runs="/runs", now=1000.0):
    def run_export(dest, sources, t0, t1, *, flush, exclusive, on_ok, on_fail):
        exports.append(SimpleNamespace(dest=dest, t0=t0, t1=t1, flush=flush,
                                       exclusive=exclusive, on_ok=on_ok))
    return RecordingController(
        markers=markers, resolver=object(), store_writer=None, run_export=run_export,
        runs_dir=lambda: runs, export_sources=lambda: ["dev/ch"], now=lambda: now)


def test_add_closed_makes_a_closed_recording_and_exports_it():
    markers, exports = _Markers(), []
    rc = _controller(markers, exports)
    mid = rc.add_closed(400.0, 460.0, label="", comment="", severity="warn")
    m = markers.get(mid)
    assert (m.kind, m.t, m.t_end, m.label) == (RECORDING, 400.0, 460.0, "REC")
    assert markers.adds[0][1]["severity"] == "warn"
    assert not rc.recording                            # no open recording involved
    (e,) = exports
    assert (e.t0, e.t1, e.flush, e.exclusive) == (400.0, 460.0, True, f"export:{mid}")
    e.on_ok({"sources": ["a", "b"]})
    assert m.run_dir == e.dest and m.comment == "2 sources"   # like a Stop
    for t0, t1 in ((460.0, 460.0), (470.0, 460.0), (900.0, 1000.5), (float("nan"), 5.0)):
        with pytest.raises(ValueError):
            rc.add_closed(t0, t1)
    assert len(markers.m) == 1 and len(exports) == 1           # nothing made


def test_export_keeps_a_comment_the_user_wrote():
    """The export used to overwrite the comment with "N sources": a recording
    added with a comment (or record.start {comment}) lost it at Stop."""
    markers, exports = _Markers(), []
    rc = _controller(markers, exports)
    mid = rc.add_closed(400.0, 460.0, comment="anneal at 300 K")
    exports[-1].on_ok({"sources": ["a"]})
    assert markers.get(mid).comment == "anneal at 300 K"
    assert markers.get(mid).run_dir == exports[-1].dest
    rc.toggle()                                         # ● Record …
    mid = rc.open_mid
    assert markers.get(mid).comment == OPEN_COMMENT
    markers.update(mid, comment="ramp 2")               # … the user names it …
    rc.toggle()                                         # … ■ Stop
    exports[-1].on_ok({"sources": ["a"]})
    assert markers.get(mid).comment == "ramp 2"


def test_two_recordings_starting_in_the_same_second_get_their_own_bundle(tmp_path):
    """Export overwrites its folder: a recording added afterwards at an existing
    recording's start second (or one made twice) must not take over its bundle."""
    runs = tmp_path / "reports"
    runs.mkdir()
    markers, exports = _Markers(), []
    rc = _controller(markers, exports, runs=str(runs))
    rc.add_closed(400.2, 460.0)
    rc.add_closed(400.7, 430.0)                         # same second, not yet on disk
    a, b = exports[0].dest, exports[1].dest
    assert a != b and b == a + "_2"
    os.makedirs(a + "_3")                               # a folder already there (an
    rc.add_closed(400.0, 410.0)                         # earlier session's) is kept
    assert exports[2].dest == a + "_4"


# -- the dialog: the recording mode and the tag mode's side bug --------------------
def test_recording_dialog_prefills_start_end_and_fixes_the_type(qapp):
    now = time.time()
    t0, t1 = now - 3600.123456, now - 3540.5
    d = _MarkerDialog(t=t0, t_end=t1)
    try:
        assert d.windowTitle() == "Recording"
        rows = _labels(d)
        assert rows[:3] == ["Start", "End", "Length"] and "Time" not in rows
        assert rows[rows.index("Length") + 1] == "1 min"   # 59.62… s, rounded
        assert d.kind() == RECORDING and not d._kind.isEnabled()
        f = d.fields()
        assert (f["t"], f["t_end"], f["kind"]) == (t0, t1, RECORDING)   # exact, untouched
        assert f["label"] == "" and d._label.placeholderText() == "REC"
        # an edited time is read back (whole seconds as shown)
        d._span[0].setDateTime(QDateTime.fromSecsSinceEpoch(int(now - 7200)))
        assert d.fields()["t"] == float(int(now - 7200))
        d.accept()
        assert d.result() == QDialog.DialogCode.Accepted
    finally:
        d.deleteLater()


def test_recording_dialog_refuses_an_end_in_the_future_or_before_the_start(qapp):
    now = time.time()
    d = _MarkerDialog(t=now - 600, t_end=now - 540)
    try:
        d._span[1].setDateTime(QDateTime.fromSecsSinceEpoch(int(now + 3600)))
        d.accept()
        assert d.result() != QDialog.DialogCode.Accepted
        assert "future" in d.refusal()
        d._span[1].setDateTime(QDateTime.fromSecsSinceEpoch(int(now - 1200)))
        d.accept()
        assert d.result() != QDialog.DialogCode.Accepted
        assert d.refusal() == "The end must be after the start."
    finally:
        d.deleteLater()


@pytest.mark.parametrize("typed", ["recording", "media"])
def test_tag_dialog_never_yields_a_recording_or_a_photo(qapp, typed):
    """The editable Type combo let a typed "recording" through: an OPEN recording
    (no end), which the next start then closed at the last stored sample."""
    d = _MarkerDialog(t=time.time() - 60)
    try:
        d._kind.setCurrentText(typed)
        d.accept()
        assert d.result() != QDialog.DialogCode.Accepted
        assert f"“{typed}”" in d.refusal()
        d._kind.setCurrentText("note")                   # any other type still goes
        d.accept()
        assert d.result() == QDialog.DialogCode.Accepted
    finally:
        d.deleteLater()
    edit = _MarkerDialog("REC", kind=RECORDING, lock_kind=True)   # editing a recording:
    try:
        edit.accept()                                    # its fixed type is fine
        assert edit.result() == QDialog.DialogCode.Accepted
    finally:
        edit.deleteLater()


def test_window_tag_dialog_cannot_make_an_open_recording(qapp, make_window, monkeypatch):
    w = make_window()

    def fake_exec(self):                                 # the user types the type, OK
        self._kind.setCurrentText("recording")
        self.accept()
        return self.result()

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    w._add_tag_at(time.time() - 600)
    assert not [m for m in w.dashboard.markers.all() if m.kind == RECORDING]


# -- the entry points ----------------------------------------------------------------
def test_chart_and_waterfall_entries_pass_the_time_and_the_visible_span(qapp):
    from ferrodac.ui.panels import ChartPanel, SpectrumWaterfallPanel, WaterfallPanel
    now = time.time()
    chart, wf, swf = ChartPanel(), WaterfallPanel(), SpectrumWaterfallPanel()
    try:
        for panel, vb, axis in ((chart, chart._pi.vb, 0),
                                (wf, wf.plot.getViewBox(), 1),
                                (swf, swf.p_wf.getViewBox(), 1)):
            name = type(panel).__name__
            entry = panel._tag_menu
            if axis == 0:
                vb.setXRange(now - 4000, now - 3400, padding=0)
            else:
                vb.setYRange(now - 4000, now - 3400, padding=0)
            entry.refresh()
            assert not entry.rec_action.isVisible(), name       # hidden until wired
            got = []
            panel.on_add_recording = lambda t, v, got=got: got.append((t, v))
            t = now - 3700
            panel._menu_t = t
            entry.refresh()
            rec = entry.rec_action
            assert rec.isVisible() and rec.isEnabled(), name
            assert rec.text() == f"Add recording at {clock_text(t)}…", name
            rec.trigger()
            assert got == [(pytest.approx(t), pytest.approx(600.0, rel=1e-3))], name
            panel._menu_t = now + 30                            # right of the live edge
            entry.refresh()
            assert not rec.isEnabled() and rec.text().endswith("not recorded yet"), name
            assert entry.sep.isVisible(), name
    finally:
        for panel in (chart, wf, swf):
            panel.deleteLater()


def test_window_chart_entry_adds_an_ordinary_recording(qapp, make_window, monkeypatch):
    w = make_window()
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    assert chart.on_add_recording is not None                   # wired by the app
    markers = w.dashboard.markers
    markers.default_projects = ["p-active"]
    markers.set_sample_resolver(lambda t: "w7")                 # the sample mounted then
    published = []
    markers.tag_changed.connect(published.append)
    seen = []

    def fake_exec(self):
        seen.append(_labels(self))
        self._label.setText("anneal")
        self._comment.setText("300 K step")
        return 1

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    now = time.time()
    chart._pi.vb.setXRange(now - 7200, now - 6600, padding=0)  # 10 min shown, an hour ago
    t = now - 7000
    chart._menu_t = t
    chart._tag_menu.refresh()
    chart._tag_menu.rec_action.trigger()
    (rec,) = [m for m in markers.all() if m.kind == RECORDING]
    assert seen[-1][:3] == ["Start", "End", "Length"]
    assert rec.t == pytest.approx(t) and rec.t_end == pytest.approx(t + 60.0, rel=1e-6)
    assert (rec.label, rec.comment) == ("anneal", "300 K step")
    assert rec.projects == ["p-active"] and "sample:w7" in rec.refs
    assert published.count(rec.id) == 1                          # one hub publish
    # finalised like a Stop: the bundle lands in the runs folder, run_dir on the tag
    assert _process_until(qapp, lambda: markers.get(rec.id).run_dir)
    run_dir = markers.get(rec.id).run_dir
    assert os.path.isfile(os.path.join(run_dir, "manifest.json"))
    assert os.path.dirname(run_dir) == w._runs_dir()
    assert markers.get(rec.id).comment == "300 K step"          # the user's text stays


def test_window_clamps_to_now_and_refuses_the_future(qapp, make_window, monkeypatch):
    w = make_window()
    opened = []

    def fake_exec(self):
        opened.append(self.fields())
        return 1

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    before = time.time()
    mid = w._add_recording_at(before - 20, 600.0)               # +60 s would pass now
    m = w.dashboard.markers.get(mid)
    assert m.t == pytest.approx(before - 20)
    assert before <= m.t_end <= time.time()                     # ends at now, not later
    n = len(w.dashboard.markers.all())
    for t in (time.time() + 120, time.time() - 1):              # the future; the last instant
        assert w._add_recording_at(t, 600.0) is None
        msg = w.statusBar().currentMessage()
        assert msg.startswith(f"No recording added at {clock_text(t)}")
        assert ("not recorded yet" in msg) or ("too close to now" in msg)
    assert len(opened) == 1 and len(w.dashboard.markers.all()) == n   # no dialog, no tag
    assert w._add_recording_at(time.time() - 3600) is not None  # no span: the charts'
    assert opened[-1]["t_end"] - opened[-1]["t"] == pytest.approx(
        w._charts_visible_span() / 10, rel=1e-6)
    # an off-screen copy never offers it; a chart or waterfall added later does
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    cp = w.dashboard.offscreen_copy(chart, {})
    try:
        assert cp.on_add_recording is None
    finally:
        cp.deleteLater()
    for kind in ("chart", "waterfall", "specwf"):
        pid = w.dashboard.add_panel(kind)
        assert w.dashboard.panel(pid).on_add_recording is not None, kind


def test_event_card_offers_a_recording_at_its_time(qapp, make_window, monkeypatch):
    w = make_window()
    panel = w.events_panel
    assert panel.on_add_recording is not None                    # wired by the app
    t = time.time() - 1800.0
    mid = w.dashboard.markers.add(t, label="LN2 fill on", kind="ln2-fill-on")
    placed = []
    panel.on_add_recording = lambda t, v: placed.append((t, v))
    panel.visible_span = lambda: 300.0
    menu = panel._group_menu(mid)
    acts = menu.actions()
    assert acts[0].text() == f"Add tag at {clock_text(t)}…"
    assert acts[1].text() == f"Add recording at {clock_text(t)}…" and acts[1].isEnabled()
    assert acts[1].toolTip() and acts[2].isSeparator()
    acts[1].trigger()
    assert placed == [(pytest.approx(t), 300.0)]
    menu.deleteLater()
    later = w.dashboard.markers.add(time.time() + 600, label="planned")
    menu = panel._group_menu(later)                              # a tag in the future
    assert not menu.actions()[1].isEnabled()
    menu.deleteLater()


def test_timeline_ribbon_and_previews_offer_a_recording(qapp, make_window):
    w = make_window()
    w._open_timeline()
    qapp.processEvents()
    win = w._timeline_win
    assert win.on_add_recording is not None                      # wired by the app
    placed = []
    win.on_add_recording = lambda t, v: placed.append((t, v))
    tm = win._ribbon_tag_menu
    now = time.time()
    tm.plot.getPlotItem().getViewBox().setXRange(now - 86400, now, padding=0)
    t = now - 7200.0
    menu = tm.menu(t)
    texts = [a.text() for a in menu.actions()]
    assert texts == [f"Add tag at {clock_text(t)}…", f"Add recording at {clock_text(t)}…"]
    menu.actions()[1].trigger()
    assert placed == [(pytest.approx(t), pytest.approx(86400.0, rel=1e-3))]
    menu.deleteLater()
    win.on_add_tag = None                                        # the recording alone
    assert [a.text() for a in tm.menu(t).actions()] == [f"Add recording at {clock_text(t)}…"]
    w.close()


# -- the local API -------------------------------------------------------------------
@pytest.mark.ui
def test_record_add_verb_and_no_open_recording_through_tag_add(control_surface):
    from ferrodac.core.control import ControlError, ScopeError
    w, s = control_surface
    now = time.time()
    out = s.dispatch("record.add", {"t0": now - 600, "t1": now - 540, "label": "run 4",
                                    "comment": "bake"}, scope="control")
    m = w.dashboard.markers.get(out["mid"])
    assert (m.kind, m.t, m.t_end, m.label, m.comment) == (
        RECORDING, now - 600, now - 540, "run 4", "bake")
    assert out["ok"] is True and out["t1"] == now - 540
    for bad in ({"t0": now - 60, "t1": now + 600},       # the future
                {"t0": now - 60, "t1": now - 60},        # empty
                {"t0": now - 60}):                       # no end
        with pytest.raises(ControlError):
            s.dispatch("record.add", bad, scope="control")
    with pytest.raises(ScopeError):
        s.dispatch("record.add", {"t0": now - 60, "t1": now - 30}, scope="read")
    n = len(w.dashboard.markers.all())
    with pytest.raises(ControlError, match="t_end"):         # an open recording: refused
        s.dispatch("tag.add", {"label": "x", "kind": "recording", "t": now - 60},
                   scope="control")
    assert len(w.dashboard.markers.all()) == n
    out = s.dispatch("tag.add", {"label": "x", "kind": "recording", "t": now - 60,
                                 "t_end": now - 30}, scope="control")
    assert w.dashboard.markers.get(out["id"]).t_end == now - 30    # with an end: as before
