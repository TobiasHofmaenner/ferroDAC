"""Events dock clutter controls (user request 2026-12-01): hide one tag and the
'Hidden (N)' mode, the Filters section (group axis + one checkbox per value, All /
None / Reset), the search box (narrows the list, never the charts), the wall-clock
stamp and type on a card, the card's right-click group menu, hover → the tag's
line thickens in a chart, and the dialog that edits type, severity and colour."""

import time
import types

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui

T = 1.7e9


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _catalog():
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import ORIGIN_DEVICE, RECORDING
    m = MarkerModel()
    ids = {}
    for i in range(3):
        ids[f"ln2-{i}"] = m.add(T + i, label="LN2 Valve opened", kind="ln2-open",
                                origin_kind=ORIGIN_DEVICE, origin_id="lsc-1")
    ids["vent"] = m.add(T + 10, label="Vent Valve closed", kind="vent-close",
                        origin_kind=ORIGIN_DEVICE, origin_id="lsc-1", severity="warn")
    ids["note"] = m.add(T + 20, label="sample in", comment="Au on Si")
    ids["rec"] = m.add(T + 30, kind=RECORDING, label="REC", t_end=T + 90)
    return m, ids


def _panel(qapp, markers):
    from ferrodac.ui.docks import EventsPanel
    clock = types.SimpleNamespace(rel=lambda t: t - T)
    p = EventsPanel(markers, clock, names_provider=lambda axis: {"lsc-1": "Ferrovac LSC"} if axis == "device" else {})
    p.show()
    assert _process_until(qapp, lambda: p._built and len(p._cards) == 6)
    return p


def _dispose(qapp, *widgets):
    for w in widgets:
        w.close()
        w.deleteLater()
    qapp.processEvents()


def _button(card, text, tip=""):
    """The card's one tool button with this text (and tooltip prefix)."""
    from qtpy.QtWidgets import QToolButton
    hits = [b for b in card.findChildren(QToolButton)
            if b.text() == text and b.toolTip().startswith(tip)]
    assert len(hits) == 1, (text, [(b.text(), b.toolTip()) for b in card.findChildren(QToolButton)])
    return hits[0]


def _texts(card):
    from qtpy.QtWidgets import QLabel
    return [lb.text() for lb in card.findChildren(QLabel)]


def test_eye_hides_the_tag_and_hidden_mode_lists_it_for_unhiding(qapp):
    m, ids = _catalog()
    p = _panel(qapp, m)
    try:
        _button(p._cards[ids["note"]][0], "👁").click()
        assert _process_until(qapp, lambda: ids["note"] not in p._cards)
        assert ids["note"] not in {x.id for x in m.visible()}      # charts drop it too
        assert p._hidden_btn.isVisible() and p._hidden_btn.text() == "Hidden (1)"
        assert p._label.text() == "Events  (5/6)"
        p._hidden_btn.setChecked(True)                             # list the hidden too
        assert _process_until(qapp, lambda: ids["note"] in p._cards)
        card = p._cards[ids["note"]][0]
        assert "dashed" in card.styleSheet()                       # greyed
        _button(card, "⊘", "Hidden with 👁").click()
        assert _process_until(
            qapp, lambda: ids["note"] in p._cards
            and "dashed" not in p._cards[ids["note"]][0].styleSheet())
        assert m.hidden_count() == 0
        _button(p._cards[ids["note"]][0], "👁")                    # back to hideable
    finally:
        _dispose(qapp, p)


def test_filters_section_hides_groups_in_bulk(qapp):
    m, ids = _catalog()
    p = _panel(qapp, m)
    try:
        assert p._filters is not None and p._filter_axis == "label"
        rows = p._filter_rows
        assert list(rows)[0] == "LN2 Valve opened"                # most frequent first
        assert rows["LN2 Valve opened"].text() == "LN2 Valve opened  (3)"
        rows["LN2 Valve opened"].setChecked(False)
        assert _process_until(qapp, lambda: ids["ln2-0"] not in p._cards)
        assert {x.id for x in m.visible()} == {ids["vent"], ids["note"], ids["rec"]}
        assert p._filters._btn.text() == "Filters  (1)"
        assert not p._filter_rows["LN2 Valve opened"].isChecked()  # the row stays unticked
        # a card hidden by a group says so, and the button shows the group again
        p._hidden_btn.setChecked(True)
        assert _process_until(qapp, lambda: ids["ln2-0"] in p._cards)
        filtered = _button(p._cards[ids["ln2-0"]][0], "⊘", "Hidden with the label group")
        assert "LN2 Valve opened" in filtered.toolTip()
        filtered.click()
        assert _process_until(qapp, lambda: m.hidden_count() == 0)
        p._hidden_btn.setChecked(False)
        # the device axis: names from the provider; None hides every group on it
        p._axis_box.setCurrentIndex(1)
        assert p._filter_axis == "device"
        assert p._filter_rows["lsc-1"].text() == "Ferrovac LSC  (4)"
        p._set_axis_hidden(True)
        assert _process_until(qapp, lambda: set(p._cards) == {ids["note"], ids["rec"]})
        assert m.hidden_groups == {"device:lsc-1"}
        m.unhide_all()                                             # what Reset does
        assert _process_until(qapp, lambda: len(p._cards) == 6)
        assert p._filter_rows["lsc-1"].isChecked()
    finally:
        _dispose(qapp, p)


def test_search_narrows_the_list_not_the_charts(qapp):
    m, ids = _catalog()
    p = _panel(qapp, m)
    try:
        p._search.setText("vent")
        assert _process_until(qapp, lambda: set(p._cards) == {ids["vent"]})
        assert len(m.visible()) == 6                               # charts unaffected
        assert p._label.text() == "Events  (1/6)"
        p._search.setText("ferrovac warn")                         # device name AND severity
        assert _process_until(qapp, lambda: set(p._cards) == {ids["vent"]})
        p._search.setText("au on")                                 # the comment
        assert _process_until(qapp, lambda: set(p._cards) == {ids["note"]})
        p._search.setText("zzz")
        assert _process_until(qapp, lambda: not p._cards and p._placeholder is not None)
        assert "No tags match" in p._placeholder.text()
        p._search.clear()
        assert _process_until(qapp, lambda: len(p._cards) == 6)
    finally:
        _dispose(qapp, p)


def test_cards_carry_the_wall_clock_time_type_and_severity(qapp):
    from ferrodac.ui.docks import _clock_text, _duration_text
    m, ids = _catalog()
    p = _panel(qapp, m)
    try:
        stamp = _clock_text(T + 10)
        assert f"⚠ warn · vent-close · {stamp}" in _texts(p._cards[ids["vent"]][0])
        assert _clock_text(T + 20) in _texts(p._cards[ids["note"]][0])   # a plain tag
        rec = [t for t in _texts(p._cards[ids["rec"]][0]) if " – " in t]
        assert rec == [f"{_clock_text(T + 30)} – {_clock_text(T + 90, ref=T + 30)} · 1 min"]
        # the session clock survives in the tooltip
        from qtpy.QtWidgets import QLabel
        info = [lb for lb in p._cards[ids["vent"]][0].findChildren(QLabel)
                if lb.text().endswith(stamp)][0]
        assert info.toolTip().startswith("t=10.0s")
    finally:
        _dispose(qapp, p)
    # the stamp's three forms: today, this year, another year (rounded to the second)
    now = time.time()
    assert _clock_text(now) == time.strftime("%H:%M:%S", time.localtime(round(now)))
    jan1 = time.mktime((time.localtime(now).tm_year, 1, 1, 9, 30, 0, 0, 0, -1))
    if time.localtime(now)[:3] != time.localtime(jan1)[:3]:
        assert _clock_text(jan1) == "01.01. 09:30:00"
    assert _clock_text(T) == time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T)) \
        or time.localtime(T).tm_year == time.localtime(now).tm_year
    assert (_duration_text(42), _duration_text(600), _duration_text(5400)) == \
        ("42 s", "10 min", "1.5 h")


def test_card_menu_offers_group_hides_with_counts(qapp):
    m, ids = _catalog()
    p = _panel(qapp, m)
    try:
        menu = p._group_menu(ids["ln2-0"])
        texts = [a.text() for a in menu.actions()]
        assert "Hide all with label “LN2 Valve opened”  (3)" in texts
        assert "Hide all with device “Ferrovac LSC”  (4)" in texts
        assert "Hide all with type “ln2-open”  (3)" in texts
        assert "Hide all with severity “info”  (5)" in texts
        assert texts[-1] == "Edit…"
        next(a for a in menu.actions() if "label" in a.text()).trigger()
        assert _process_until(qapp, lambda: ids["ln2-0"] not in p._cards)
        assert m.hidden_groups == {"label:LN2 Valve opened"}
        again = [a.text() for a in p._group_menu(ids["ln2-1"]).actions()]
        assert "Show all with label “LN2 Valve opened”  (3)" in again   # flips to Show
        assert not any("with device" in t
                       for t in (a.text() for a in p._group_menu(ids["note"]).actions()))
        assert p._group_menu("nobody") is None
    finally:
        _dispose(qapp, p)


def test_hovering_a_card_thickens_the_tag_line_in_a_chart(qapp):
    from qtpy.QtCore import QEvent, QPointF
    from qtpy.QtGui import QEnterEvent
    from ferrodac.core.markers import SessionClock
    from ferrodac.ui.panels import ChartPanel
    m, ids = _catalog()
    p = _panel(qapp, m)
    chart = ChartPanel()
    chart.show()
    chart.attach_session(SessionClock(T), m)
    try:
        assert _process_until(qapp, lambda: ids["note"] in chart._marker_lines)
        line = chart._marker_lines[ids["note"]][0]
        w0, z0 = line.pen.widthF(), line.zValue()
        card = p._cards[ids["note"]][0]
        pt = QPointF(2, 2)
        qapp.sendEvent(card, QEnterEvent(pt, pt, pt))
        assert m.highlight == ids["note"]
        assert line.pen.widthF() == 3.0 and line.zValue() == 1000
        qapp.sendEvent(card, QEvent(QEvent.Type.Leave))
        assert m.highlight == ""
        assert line.pen.widthF() == w0 and line.zValue() == z0
        # a recording region brightens
        reg = chart._marker_lines[ids["rec"]][0]
        p._on_card_hover(ids["rec"])
        assert reg.brush.color().alpha() == 90
        p._on_card_hover(ids["note"])                              # moving to another card
        assert reg.brush.color().alpha() == 38 and line.pen.widthF() == 3.0
        # hiding the hovered tag drops the highlight and its line
        m.set_hidden(ids["note"])
        assert _process_until(qapp, lambda: ids["note"] not in chart._marker_lines)
        assert m.highlight == ""
        # the highlight survives a re-sync that keeps the item
        p._on_card_hover(ids["vent"])
        m.add(T + 500, label="later")
        assert _process_until(qapp, lambda: len(chart._marker_lines) == 6)
        assert chart._marker_lines[ids["vent"]][0].pen.widthF() == 3.0
    finally:
        _dispose(qapp, p, chart)


def test_dialog_edits_type_severity_and_colour(qapp, monkeypatch):
    from ferrodac.core.tag import color_for
    from ferrodac.ui.docks import _MarkerDialog
    d = _MarkerDialog("sample in", "", kind="tag", severity="info",
                      color=color_for("tag", "info"), kinds=["ln2-open"])
    opts = [d._kind.itemText(i) for i in range(d._kind.count())]
    assert opts[:2] == ["tag", "note"] and "ln2-open" in opts
    assert "recording" not in opts and "media" not in opts
    assert d._auto.isHidden()                                      # colour follows
    d._sev.setCurrentText("error")
    assert d.fields()["color"] == color_for("tag", "error")
    d._kind.setCurrentText("alarm")
    assert d.fields()["kind"] == "alarm"
    d.set_color("#123456")                                         # a picked colour sticks
    d._sev.setCurrentText("warn")
    assert d.fields()["color"] == "#123456" and not d._auto.isHidden()
    d._auto.click()
    assert d.fields()["color"] == color_for("alarm", "warn")
    assert d.fields() == {"label": "sample in", "comment": "", "kind": "alarm",
                          "severity": "warn", "color": color_for("alarm", "warn")}
    r = _MarkerDialog("REC", kind="recording", lock_kind=True)      # a recording's type is fixed
    assert not r._kind.isEnabled() and r.fields()["kind"] == "recording"
    d.deleteLater()
    r.deleteLater()
    # through the panel: the edit lands on the tag and the card shows it
    m, ids = _catalog()
    p = _panel(qapp, m)

    def fake_exec(self):
        self._kind.setCurrentText("alarm")
        self._sev.setCurrentText("warn")
        return 1

    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    try:
        p._edit(ids["note"])
        t = m.get(ids["note"])
        assert (t.kind, t.severity, t.color) == ("alarm", "warn", color_for("alarm", "warn"))
        assert _process_until(
            qapp, lambda: any(x.startswith("⚠ warn · alarm · ")
                              for x in _texts(p._cards[ids["note"]][0])))
        assert m.group_counts("kind")["alarm"] == 1                # filterable by type now
    finally:
        _dispose(qapp, p)


def test_sample_axis_shows_names_from_the_per_axis_provider(qapp):
    """DESIGN §18.2: the Sample axis lists sample NAMES (the provider is asked per
    axis) and "No sample" for tags without one; the device axis is unchanged."""
    from ferrodac.core.markers import MarkerModel
    from ferrodac.ui.docks import EventsPanel
    m = MarkerModel()
    m.add(T, label="on W1", refs=["sample:w1"])
    m.add(T + 1, label="plain")
    asked = []

    def names(axis):
        asked.append(axis)
        return {"w1": "Wafer 1"} if axis == "sample" else {}
    p = EventsPanel(m, types.SimpleNamespace(rel=lambda t: t - T), names_provider=names)
    p.show()
    try:
        assert _process_until(qapp, lambda: p._axis_box.count() > 0)
        p._axis_box.setCurrentIndex(p._axis_box.findData("sample"))
        assert _process_until(qapp, lambda: set(p._filter_rows) == {"w1", "(none)"})
        assert p._filter_rows["w1"].text() == "Wafer 1  (1)"
        assert p._filter_rows["(none)"].text() == "No sample  (1)"
        assert "sample" in asked and "device" in asked
    finally:
        _dispose(qapp, p)
