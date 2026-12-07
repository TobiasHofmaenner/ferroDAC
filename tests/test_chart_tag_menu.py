"""The chart's right-click *Add tag at <time>…* entry (user request, 2026-12-07):
the toolbar's tag dialog, opened for the time under the cursor, places the tag
there instead of at "now"."""

import time

import pytest
from qtpy.QtWidgets import QLabel

from ferrodac.ui._common import clock_text
from ferrodac.ui.docks import _MarkerDialog


def _labels(widget) -> list:
    return [lab.text() for lab in widget.findChildren(QLabel)]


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
        act, sep = chart._tag_action, chart._tag_sep
        texts = [a.text() for a in chart._pi.vb.menu.actions()]
        assert texts[0] == act.text() and texts[2] == "View All"   # entry, separator, pyqtgraph's
        chart._refresh_tag_action()
        assert not act.isVisible() and not sep.isVisible()         # hidden until the app wires it
        got = []
        chart.on_add_tag = got.append
        t = time.time() - 42.0
        chart._menu_t = t                                           # what the right-click recorded
        chart._refresh_tag_action()                                 # (the menu's aboutToShow)
        assert act.isVisible() and sep.isVisible()
        assert act.text() == f"Add tag at {clock_text(t)}…"
        act.trigger()
        assert got == [pytest.approx(t)]
        chart.on_add_tag = None                                     # unwired again: inert
        act.trigger()
        assert len(got) == 1
    finally:
        chart.deleteLater()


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
    chart._refresh_tag_action()
    chart._tag_action.trigger()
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
    # a chart added later is wired too
    pid = w.dashboard.add_panel("chart")
    assert w.dashboard.panel(pid).on_add_tag is not None
