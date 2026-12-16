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
from qtpy.QtCore import QDateTime, Qt
from qtpy.QtWidgets import QDialog, QLabel

from ferrodac.core.recording import (DEFAULT_VISIBLE_S, EARLIEST_T, LONG_RECORDING_S,
                                     NOT_YET, OPEN_COMMENT, TOO_CLOSE, TOO_EARLY,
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
    # the last instant: less than a second (1 % of a view under 100 s) is left
    assert past_span(now - 0.5, 600.0, now) == (now - 0.5, now - 0.5, TOO_CLOSE)
    assert past_span(now - 3, 600.0, now) == (now - 3, now, "")
    assert past_span(now - 0.04, 5.0, now)[2] == TOO_CLOSE          # 0.05 s of a 5 s view
    assert past_span(now - 0.06, 5.0, now) == (now - 0.06, now, "")
    for unknown in (None, 0, -5, float("nan"), float("inf"), "x"):
        assert past_span(now - 3600, unknown, now)[1] == now - 3600 + DEFAULT_VISIBLE_S / 10


def test_a_wide_view_still_offers_the_last_hour():
    """The "too close to now" rule used to scale with the view (1 % of a week is
    1.7 h): on the Timeline zoomed to a week, the last hour could not be recorded."""
    now = 1_700_000_000.0
    week = 7 * 86400.0
    assert past_span(now - 3600, week, now) == (now - 3600, now, "")
    assert past_span(now - 600, 86400.0, now) == (now - 600, now, "")       # a day's view


def test_no_recording_before_2000():
    """An empty chart's axis shows 1970 (pyqtgraph's default range [0, 1]): no
    recording there — and none through add_closed (a pre-1970 start also breaks
    Windows' localtime when the run folder is named)."""
    now = 1_700_000_000.0
    assert past_span(0.5, 1.0, now) == (0.5, 0.5, TOO_EARLY)
    assert past_span(EARLIEST_T - 1, 600.0, now)[2] == TOO_EARLY
    assert past_span(EARLIEST_T, 600.0, now) == (EARLIEST_T, EARLIEST_T + 60.0, "")
    text, enabled, tip = recording_entry(0.5, 1.0, now)
    assert text == f"Add recording at {clock_text(0.5)} (no data from then)"
    assert not enabled and "no data" in tip
    markers, exports = _Markers(), []
    rc = _controller(markers, exports)
    for t0, t1 in ((-100.0, 10.0), (0.5, 60.0), (EARLIEST_T - 1, EARLIEST_T + 60)):
        with pytest.raises(ValueError, match="2000"):
            rc.add_closed(t0, t1)
    assert not markers.m and not exports                      # nothing made, nothing sent


def test_menu_entry_says_why_it_is_off_at_now_or_later():
    now = time.time()
    text, enabled, tip = recording_entry(now - 3600, 600.0, now)
    assert text == f"Add recording at {clock_text(now - 3600)}…" and enabled and tip
    assert "1 min long" in tip
    text, enabled, tip = recording_entry(now + 60, 600.0, now)
    assert text == f"Add recording at {clock_text(now + 60)} (not recorded yet)"
    assert not enabled and "use ● Record" in tip
    text, enabled, tip = recording_entry(now - 0.5, 600.0, now)
    assert text.endswith(" (too close to now)") and not enabled
    assert "pick an earlier moment" in tip                    # not only "use ● Record"
    text, enabled, tip = recording_entry(now - 3600, None, now)   # an event card
    assert enabled and "1 min long" in tip and "visible time" not in tip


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


BASE = 1_700_000_000.0                  # a time with data (2023-11-14)


def _controller(markers, exports, runs="/runs", now=BASE + 1000.0):
    def run_export(dest, sources, t0, t1, *, flush, exclusive, on_ok, on_fail):
        exports.append(SimpleNamespace(dest=dest, t0=t0, t1=t1, flush=flush,
                                       exclusive=exclusive, on_ok=on_ok))
    return RecordingController(
        markers=markers, resolver=object(), store_writer=None, run_export=run_export,
        runs_dir=lambda: runs, export_sources=lambda: ["dev/ch"], now=lambda: now)


def test_add_closed_makes_a_closed_recording_and_exports_it():
    markers, exports = _Markers(), []
    rc = _controller(markers, exports)
    mid = rc.add_closed(BASE + 400, BASE + 460, label="", comment="", severity="warn")
    m = markers.get(mid)
    assert (m.kind, m.t, m.t_end, m.label) == (RECORDING, BASE + 400, BASE + 460, "REC")
    assert markers.adds[0][1]["severity"] == "warn"
    assert not rc.recording                            # no open recording involved
    (e,) = exports
    assert (e.t0, e.t1, e.flush, e.exclusive) == (BASE + 400, BASE + 460, True,
                                                   f"export:{mid}")
    e.on_ok({"sources": ["a", "b"]})
    assert m.run_dir == e.dest and m.comment == "2 sources"   # like a Stop
    for t0, t1 in ((460.0, 460.0), (470.0, 460.0), (900.0, 1000.5), (float("nan"), 5.0)):
        with pytest.raises(ValueError):
            rc.add_closed(BASE + t0, BASE + t1)
    assert len(markers.m) == 1 and len(exports) == 1           # nothing made


def test_export_keeps_a_comment_the_user_wrote():
    """The export used to overwrite the comment with "N sources": a recording
    added with a comment (or record.start {comment}) lost it at Stop."""
    markers, exports = _Markers(), []
    rc = _controller(markers, exports)
    mid = rc.add_closed(BASE + 400, BASE + 460, comment="anneal at 300 K")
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
    rc.add_closed(BASE + 400.2, BASE + 460)
    rc.add_closed(BASE + 400.7, BASE + 430)             # same second, not yet on disk
    a, b = exports[0].dest, exports[1].dest
    assert a != b and b == a + "_2"
    os.makedirs(a + "_3")                               # a folder already there (an
    rc.add_closed(BASE + 400, BASE + 410)               # earlier session's) is kept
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
        d._span[0].setDateTime(QDateTime.fromSecsSinceEpoch(int(now - 3590)))
        assert d.fields()["t"] == float(int(now - 3590))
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
            assert not rec.isEnabled() and rec.text().endswith("(not recorded yet)"), name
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
    for t, why in ((time.time() + 120, "(not recorded yet)"),        # the future
                   (time.time() - 0.3, "(too close to now)"),        # the last instant
                   (0.5, "(no data from then)")):                    # an empty chart
        assert w._add_recording_at(t, 600.0) is None
        msg = w.statusBar().currentMessage()
        assert msg.startswith(f"No recording added at {clock_text(t)} {why}. "), msg
    assert len(opened) == 1 and len(w.dashboard.markers.all()) == n   # no dialog, no tag
    assert w._add_recording_at(time.time() - 3600) is not None  # no time axis: a minute
    assert opened[-1]["t_end"] - opened[-1]["t"] == pytest.approx(60.0, rel=1e-6)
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
    menu = panel._group_menu(mid)
    acts = menu.actions()
    assert acts[0].text() == f"Add tag at {clock_text(t)}…"
    assert acts[1].text() == f"Add recording at {clock_text(t)}…" and acts[1].isEnabled()
    assert "1 min long" in acts[1].toolTip() and acts[2].isSeparator()
    acts[1].trigger()
    assert placed == [(pytest.approx(t), None)]                  # no time axis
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


# -- review fixes: the dialog's keyboard, long spans, the card's span, the menus --------
def test_recording_dialog_opens_in_the_label_like_the_tag_dialog(qapp):
    """It opened with the keyboard in the Start's YEAR: "type a name, Enter" (the
    Add-tag habit) dropped the name and digits in it moved the start by years."""
    from qtpy.QtTest import QTest
    now = time.time()
    t0, t1 = now - 3600.0, now - 3540.0
    d = _MarkerDialog(t=t0, t_end=t1)
    try:
        d.show()
        d.activateWindow()
        qapp.processEvents()
        assert d.focusWidget() is d._label
        QTest.keyClicks(d.focusWidget(), "batch 2025")
        QTest.keyClick(d.focusWidget(), Qt.Key.Key_Return)
        qapp.processEvents()
        assert d.result() == QDialog.DialogCode.Accepted
        f = d.fields()
        assert f["label"] == "batch 2025"
        assert (f["t"], f["t_end"]) == (t0, t1)                  # the span untouched
    finally:
        d.deleteLater()


def test_recording_dialog_dates_step_seconds_and_start_no_earlier_than_2000(qapp):
    from qtpy.QtWidgets import QDateTimeEdit
    now = time.time()
    # second :30 of a minute an hour ago: at :00 the step down has nothing to step
    # (QDateTimeEdit never carries a step into the minutes; it flaked 1 run in 60)
    t0 = (now - 3600.0) // 60 * 60 + 30.0
    d = _MarkerDialog(t=t0, t_end=t0 + 60.0)
    try:
        start, end = d._span[0], d._span[1]
        for e in (start, end):
            assert e.currentSection() == QDateTimeEdit.Section.SecondSection
            assert e.minimumDateTime().toMSecsSinceEpoch() == int(EARLIEST_T * 1000)
        before = start.dateTime().toSecsSinceEpoch()
        start.stepDown()                                     # an arrow key / a wheel notch
        assert start.dateTime().toSecsSinceEpoch() == before - 1
        start.setDateTime(QDateTime.fromSecsSinceEpoch(0))   # 1970: held at the minimum
        assert d.span()[0] >= EARLIEST_T
        assert "yyyy-MM-dd HH:mm:ss" == start.displayFormat()
    finally:
        d.deleteLater()
    short = _MarkerDialog(t=now - 10.3, t_end=now - 9.8)    # half a second: the
    try:                                                     # milliseconds tell them apart
        assert short._span[0].displayFormat().endswith(".zzz")
        assert short._span[0].text() != short._span[1].text()
    finally:
        short.deleteLater()


def test_a_long_recording_names_its_cost_and_takes_a_second_ok(qapp):
    """Its export of every channel goes into the project's reports and git history
    for good: a span over an hour is never added by a single Enter."""
    now = time.time()
    d = _MarkerDialog(t=now - 2 * 86400, t_end=now - 2 * 86400 + 16.8 * 3600)
    try:
        d.show()
        qapp.processEvents()
        assert d._long.isVisible() and "16.8 h" in d._long.text()
        assert "project's reports" in d._long.text()
        d.accept()
        assert d.result() != QDialog.DialogCode.Accepted
        assert "press OK again" in d.refusal()
        span = d.span()
        d._span[1].setDateTime(QDateTime.fromSecsSinceEpoch(int(span[1]) - 600))
        d.accept()                                           # another span: asked again
        assert d.result() != QDialog.DialogCode.Accepted
        d.accept()                                           # the same span's second OK
        assert d.result() == QDialog.DialogCode.Accepted
    finally:
        d.deleteLater()
    short = _MarkerDialog(t=now - 7200, t_end=now - 7200 + LONG_RECORDING_S - 60)
    try:
        assert not short._long.isVisibleTo(short)
        short.accept()                                       # under an hour: one OK
        assert short.result() == QDialog.DialogCode.Accepted
    finally:
        short.deleteLater()


def test_refusal_line_is_shown_whole(qapp):
    """A top-level layout does not count a word-wrapped label's height: the
    refusal line was cut off until the dialog grows to it."""
    now = time.time()
    d = _MarkerDialog(t=now - 600)
    try:
        d.show()
        qapp.processEvents()
        d._kind.setCurrentText("recording")
        d.accept()
        qapp.processEvents()
        lab = d._refusal
        assert lab.isVisible() and lab.text()
        assert lab.height() >= lab.heightForWidth(lab.width())
        assert lab.geometry().bottom() < d.height()
    finally:
        d.deleteLater()


def test_event_card_recording_is_a_minute_not_the_time_since_launch(
        qapp, make_window, monkeypatch):
    """The card used the time context's window: in the default grow mode that is
    the time since the app started — 0.8 s a few seconds after launch, hours on a
    bench that has run for days."""
    w = make_window()
    tc = w.time_context
    assert tc.grow                                            # the app's default
    tc.anchor = tc.head - 8.0                                 # 8 s after launch
    assert tc.window_width == pytest.approx(8.0)
    opened = []

    def fake_exec(self):
        opened.append(self.fields())
        return 0                                             # Cancel: only the prefill

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    t = time.time() - 1800.0
    mid = w.dashboard.markers.add(t, label="LN2 fill on", kind="ln2-fill-on")
    menu = w.events_panel._group_menu(mid)
    menu.actions()[1].trigger()
    menu.deleteLater()
    assert opened[-1]["t"] == pytest.approx(t)
    assert opened[-1]["t_end"] - opened[-1]["t"] == pytest.approx(60.0, rel=1e-6)


def test_status_line_has_one_full_stop(qapp, make_window, monkeypatch):
    w = make_window()
    monkeypatch.setattr(_MarkerDialog, "exec", lambda self: 1)

    def refuse(*_a, **_k):
        raise ValueError("The Lab needs a newer ferroDAC: it cannot be curated here.")

    monkeypatch.setattr(w, "_place_recording", refuse)
    assert w._add_recording_at(time.time() - 3600, 600.0) is None
    msg = w.statusBar().currentMessage()
    assert msg == ("No recording added: The Lab needs a newer ferroDAC: it cannot be "
                   "curated here.")


def test_dark_theme_mutes_disabled_menu_entries(qapp):
    """The dark palette gives every colour group one text colour, so a disabled
    entry ("Add recording at … (not recorded yet)") looked clickable."""
    from qtpy.QtGui import QColor, QPalette

    from ferrodac.ui.app import DISABLED_MENU_TEXT, apply_dark_theme
    calls = []
    fake = SimpleNamespace(setStyle=lambda *_: None, styleHints=lambda: object(),
                           setPalette=lambda *a: calls.append(a),
                           setStyleSheet=lambda *_: None)
    apply_dark_theme(fake)
    (app_pal,) = [a[0] for a in calls if len(a) == 1]
    (menu_pal,) = [a[0] for a in calls if len(a) == 2 and a[1] in ("QMenu", b"QMenu")]
    text = QPalette.ColorRole.Text
    for role in (text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        assert menu_pal.color(QPalette.ColorGroup.Disabled, role) == QColor(DISABLED_MENU_TEXT)
        assert menu_pal.color(QPalette.ColorGroup.Active, role) == \
            app_pal.color(QPalette.ColorGroup.Active, role)
    assert app_pal.color(QPalette.ColorGroup.Disabled, text) == \
        app_pal.color(QPalette.ColorGroup.Active, text)      # the rest of the app as before


def test_timeline_preview_offers_a_recording_over_its_own_span(qapp, make_window):
    from qtpy.QtCore import Qt as _Qt
    w = make_window()
    w._open_timeline()
    qapp.processEvents()
    win = w._timeline_win
    placed = []
    win.on_add_recording = lambda t, v: placed.append((t, v))
    win._rebuild_sources(["dev/ch"], {"dev/ch": "ch"})
    win._src_list.item(0).setCheckState(_Qt.CheckState.Checked)   # a preview chart
    qapp.processEvents()
    assert win._tag_menus
    tm = win._tag_menus[-1]
    now = time.time()
    tm.plot.getPlotItem().getViewBox().setXRange(now - 7200, now - 3600, padding=0)
    t = now - 5000.0
    menu = tm.menu(t)
    rec = menu.actions()[1]
    assert rec.text() == f"Add recording at {clock_text(t)}…" and rec.isEnabled()
    rec.trigger()
    assert placed == [(pytest.approx(t), pytest.approx(3600.0, rel=1e-3))]
    menu.deleteLater()
    w.close()


def test_editing_a_tag_cannot_turn_it_into_an_open_recording(qapp, make_window,
                                                            monkeypatch):
    w = make_window()
    mid = w.dashboard.markers.add(time.time() - 600, label="note", kind="note")

    def fake_exec(self):                                 # the user types the type, OK
        self._kind.setCurrentText("recording")
        self.accept()
        return self.result()

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    w.events_panel._edit(mid)
    m = w.dashboard.markers.get(mid)
    assert m.kind == "note" and m.t_end is None


def test_an_empty_chart_offers_no_recording_in_1970(qapp):
    from ferrodac.ui.panels import ChartPanel
    chart = ChartPanel()
    try:
        chart.on_add_recording = lambda t, v: None
        chart._pi.vb.setXRange(0.0, 1.0, padding=0)         # pyqtgraph's default range
        chart._menu_t = 0.5
        chart._tag_menu.refresh()
        rec = chart._tag_menu.rec_action
        assert not rec.isEnabled() and rec.text().endswith("(no data from then)")
    finally:
        chart.deleteLater()
