"""*Add tag at <time>…* (user request, 2026-12-07): the toolbar's tag dialog,
opened for the time under the cursor, places the tag there instead of at "now" —
from a time chart's and a waterfall's right-click menu, the Timeline's ribbon and
previews, and an event card (at that event's time)."""

import time

import pytest
from qtpy.QtCore import QPointF
from qtpy.QtWidgets import QLabel

from ferrodac.ui._common import clock_text
from ferrodac.ui.docks import _MarkerDialog


def _labels(widget) -> list:
    return [lab.text() for lab in widget.findChildren(QLabel)]


class _RightClick:
    """What the ViewBox's raiseContextMenu reads off a right-click."""

    def __init__(self, scene_pos):
        self._p = scene_pos
        self.acceptedItem = None                  # read by the scene's parent menus

    def scenePos(self):
        return self._p

    def screenPos(self):
        return QPointF(0.0, 0.0)


def _right_click_at(qapp, panel, vb, x, y):
    """Raise the ViewBox menu as a right-click at DATA (x, y) would, then close it."""
    panel.resize(500, 320)
    panel.show()
    qapp.processEvents()
    vb.raiseContextMenu(_RightClick(vb.mapViewToScene(QPointF(x, y))))
    vb.menu.hide()


def test_dialog_shows_the_preset_time_as_its_first_row(qapp):
    t = time.time() - 3 * 86400                       # another day → stamp carries the date
    d = _MarkerDialog(t=t)
    rows = _labels(d)
    assert rows[:2] == ["Time", clock_text(t)]
    assert d.fields()["kind"] == "tag"               # the rest of the dialog is unchanged
    plain = _MarkerDialog()                           # the toolbar's dialog says nothing about time
    assert "Time" not in _labels(plain)
    d.deleteLater()
    plain.deleteLater()


def test_chart_entry_heads_the_menu_names_the_time_and_calls_back(qapp):
    from ferrodac.ui.panels import ChartPanel
    chart = ChartPanel()
    try:
        entry = chart._tag_menu
        act, sep = entry.action, entry.sep
        texts = [a.text() for a in chart._pi.vb.menu.actions()]
        assert texts[0] == act.text()                               # the entry heads the menu,
        assert texts[1] == entry.rec_action.text()                  # Add recording at … next,
        assert texts[2] == "Lock tags"                              # the tag lock,
        assert texts[4] == "View All"                               # a separator, pyqtgraph's
        entry.refresh()
        assert not act.isVisible() and not sep.isVisible()         # hidden until the app wires it
        got = []
        chart.on_add_tag = got.append
        t = time.time() - 42.0
        chart._menu_t = t                                           # what the right-click recorded
        entry.refresh()                                             # (the menu's aboutToShow)
        assert act.isVisible() and sep.isVisible()
        assert act.text() == f"Add tag at {clock_text(t)}…"
        act.trigger()
        assert got == [pytest.approx(t)]
        chart.on_add_tag = None                                     # unwired again: inert
        act.trigger()
        assert len(got) == 1
    finally:
        chart.deleteLater()


def test_clock_text_rounds_to_the_second():
    """A right-click mapped scene→view lands a few 100 µs off the whole second it
    means (CI's offscreen geometry showed 22:13:19 for 22:13:20): the stamp rounds."""
    from ferrodac.ui._common import clock_text
    t = 1_700_000_000.0
    assert clock_text(t - 0.0004) == clock_text(t) == clock_text(t + 0.0004)
    assert clock_text(t + 0.6) == clock_text(t + 1.0)


def test_right_click_records_x_on_a_chart_and_y_on_a_waterfall(qapp):
    from ferrodac.ui.panels import ChartPanel, SpectrumWaterfallPanel, WaterfallPanel
    t = 1_700_000_000.0
    chart = ChartPanel()
    wf = WaterfallPanel()
    swf = SpectrumWaterfallPanel()
    try:
        for panel, vb, x, y in ((chart, chart._pi.vb, t, 3.0),
                                (wf, wf.plot.getViewBox(), 17.0, t),
                                (swf, swf.p_wf.getViewBox(), 17.0, t)):
            panel.on_add_tag = lambda _t: None
            _right_click_at(qapp, panel, vb, x, y)
            assert panel._menu_t == pytest.approx(t, abs=1e-3), type(panel).__name__
            assert panel._tag_menu.action.text() == f"Add tag at {clock_text(t)}…"
        # the waterfalls carry the entry too, hidden until wired, and it calls back with y
        for panel in (wf, swf):
            got = []
            panel.on_add_tag = None
            panel._tag_menu.refresh()
            assert not panel._tag_menu.action.isVisible()
            panel.on_add_tag = got.append
            panel._tag_menu.refresh()
            panel._tag_menu.action.trigger()
            assert got == [pytest.approx(t, abs=1e-3)]
    finally:
        for panel in (chart, wf, swf):
            panel.deleteLater()


def test_window_places_the_tag_at_the_clicked_time(qapp, make_window, monkeypatch):
    w = make_window()
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    assert chart.on_add_tag is not None                             # wired by the app
    seen = []

    def fake_exec(self):
        seen.append(_labels(self))
        self._label.setText("valve closed")
        return 1
    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    t = time.time() - 600.0
    chart._menu_t = t
    chart._tag_menu.refresh()
    chart._tag_menu.action.trigger()
    tags = [m for m in w.dashboard.markers.all() if m.label == "valve closed"]
    assert len(tags) == 1 and tags[0].t == pytest.approx(t) and tags[0].kind == "tag"
    assert seen[-1][:2] == ["Time", clock_text(t)]
    # the toolbar's ＋ Tag still stamps "now" and shows no time row
    before = time.time()
    w._add_tag()
    tags = [m for m in w.dashboard.markers.all() if m.label == "valve closed"]
    assert len(tags) == 2 and before <= max(m.t for m in tags) <= time.time()
    assert "Time" not in seen[-1]
    # an off-screen copy (the plot export) never offers the entry
    cp = w.dashboard.offscreen_copy(chart, {})
    try:
        assert cp.on_add_tag is None
    finally:
        cp.deleteLater()
    # a chart or waterfall added later is wired too
    for kind in ("chart", "waterfall", "specwf"):
        pid = w.dashboard.add_panel(kind)
        assert w.dashboard.panel(pid).on_add_tag is not None, kind


def test_event_card_offers_its_time_and_the_background_offers_now(qapp, make_window,
                                                                   monkeypatch):
    w = make_window()
    panel = w.events_panel
    t = time.time() - 1800.0
    mid = w.dashboard.markers.add(t, label="LN2 fill on", kind="ln2-fill-on")
    placed = []
    monkeypatch.setattr(w, "_add_tag_at", placed.append)
    panel._on_add_tag = w._add_tag_at                               # (bound at construction)
    menu = panel._group_menu(mid)
    acts = menu.actions()
    assert acts[0].text() == f"Add tag at {clock_text(t)}…" and acts[2].isSeparator()
    assert acts[1].text() == f"Add recording at {clock_text(t)}…"  # (request #17)
    assert any(a.text() == "Edit…" for a in acts)                 # the old entries follow
    acts[0].trigger()
    assert placed == [pytest.approx(t)]
    bg = panel._background_menu()
    assert [a.text() for a in bg.actions()] == ["Add tag…"]
    bg.actions()[0].trigger()
    assert placed[-1] is None                                       # → stamped now
    menu.deleteLater()
    bg.deleteLater()


def test_timeline_ribbon_and_previews_offer_the_entry(qapp, make_window, monkeypatch):
    w = make_window()
    w._open_timeline()
    qapp.processEvents()
    win = w._timeline_win
    assert win.on_add_tag is not None                               # wired by the app
    placed = []
    monkeypatch.setattr(w, "_add_tag_at", placed.append)
    win.on_add_tag = w._add_tag_at
    tm = win._ribbon_tag_menu
    t = time.time() - 7200.0
    menu = tm.menu(t)
    assert [a.text() for a in menu.actions()][0] == f"Add tag at {clock_text(t)}…"
    menu.actions()[0].trigger()
    assert placed == [pytest.approx(t)]
    menu.deleteLater()
    # the x under the cursor is the data time
    vb = win.ribbon.getPlotItem().getViewBox()
    assert tm.time_at(vb.mapViewToScene(QPointF(t, 0.5))) == pytest.approx(t, abs=1e-3)
    win.on_add_tag = None                                           # unwired: no menu at all
    win.on_add_recording = None
    assert tm.menu(t) is None
    w.close()
