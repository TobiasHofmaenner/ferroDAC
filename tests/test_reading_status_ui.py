"""An instrument-reported condition on every live scalar display (user request
2026-12-14: "show underrange, this is better than just --").

A TPG 256 A gauge below its measuring range reads STATUS_UNDERRANGE. The 7-seg
readout shows the word in the LCD's place (a QLCDNumber draws digits only), the
gauge writes it where the value goes, a bar names it and a Sources card shows it.
A failed read (status 1) and a flagged-invalid value (2) keep the old look."""

import types

import numpy as np
import pytest

pytest.importorskip("qtpy")

from ferrodac.core.reading import (STATUS_FAILED, STATUS_INVALID, STATUS_OK,  # noqa: E402
                                   STATUS_SENSOR_OFF, STATUS_UNDERRANGE, Reading)

pytestmark = pytest.mark.ui

T = 1.7e9
KEY = "tpg:COM7/ch5"
SRC = types.SimpleNamespace(name="CH5 FullRange CC", label="TPG · CH5 FullRange CC",
                            unit="mbar", dtype="float")


def _reading(t, value, status=0):
    dev, _, src = KEY.rpartition("/")
    return Reading(dev, src, t, value, status)


def _is_amber(c) -> bool:
    """(Near) the flag amber #f0b429 — and no channel colour (#ffd54f, #ff8a65 …)."""
    return abs(c.red() - 240) < 25 and abs(c.green() - 180) < 25 and abs(c.blue() - 41) < 30


def _amber_pixels(widget) -> int:
    img = widget.grab().toImage()
    return sum(_is_amber(img.pixelColor(x, y))
               for y in range(0, img.height(), 2) for x in range(0, img.width(), 2))


def _numeric(qapp, w=260, h=150):
    from ferrodac.ui.panels import NumericPanel
    panel = NumericPanel()
    panel.add_source(KEY, SRC)
    panel.resize(w, h)
    panel.show()
    qapp.processEvents()
    return panel, panel._readouts[KEY]


def test_the_7seg_readout_shows_underrange_as_a_word_in_place_of_the_digits(qapp):
    panel, ro = _numeric(qapp)
    try:
        panel.feed([_reading(T, float("nan"), STATUS_UNDERRANGE)])
        qapp.processEvents()
        assert ro.flagged() == "Underrange"
        assert ro.flag.isVisible() and not ro.lcd.isVisible()   # seen without a hover
        assert ro.flag.text == "Underrange"
        assert _amber_pixels(ro.flag) > 20                      # the word is painted

        panel.feed([_reading(T + 1, 7.0)])                      # back in range: digits
        qapp.processEvents()
        assert ro.flagged() == "" and ro.lcd.isVisible() and not ro.flag.isVisible()
        assert ro.lcd.value() == 7.0
    finally:
        panel.close()
        panel.deleteLater()


@pytest.mark.parametrize("status", [STATUS_FAILED, STATUS_INVALID, 99])
def test_a_failed_or_unnamed_status_keeps_the_dashes(qapp, status):
    panel, ro = _numeric(qapp)
    try:
        panel.feed([_reading(T, 7.0)])
        panel.feed([_reading(T + 1, float("nan"), status)])
        qapp.processEvents()
        assert ro.flagged() == "" and ro.lcd.isVisible() and not ro.flag.isVisible()
        assert ro.lcd.value() == 0.0                            # "----", not the last 7
        assert _amber_pixels(ro) == 0
    finally:
        panel.close()
        panel.deleteLater()


def test_the_word_fits_a_small_readout_and_never_widens_it(qapp):
    panel, ro = _numeric(qapp, 110, 90)
    try:
        before = panel.minimumSizeHint().width()
        panel.feed([_reading(T, float("nan"), STATUS_UNDERRANGE)])
        qapp.processEvents()
        assert panel.minimumSizeHint().width() == before
        assert ro.flag.width() <= panel.width()
        img = ro.flag.grab().toImage()
        assert _amber_pixels(ro.flag) > 5
        # shrunk to fit: the word ends inside the content rect with room to spare.
        # (drawText clips to that rect, so an unshrunk word would run right up to
        # its edges, cut, rather than spill onto the frame.)
        cols = [x for x in range(img.width())
                if any(_is_amber(img.pixelColor(x, y)) for y in range(img.height()))]
        cr = ro.flag.contentsRect()
        assert cols and min(cols) > cr.left() + 1 and max(cols) < cr.right() - 1
    finally:
        panel.close()
        panel.deleteLater()


def test_the_gauge_writes_the_condition_where_the_value_goes(qapp):
    from ferrodac.ui.panels import GaugePanel
    g = GaugePanel()
    g.add_source(KEY, SRC)
    g.resize(260, 260)
    g.show()
    try:
        g.feed([_reading(T, float("nan"), STATUS_FAILED)])
        assert g.face.value is None and g.face.flag == ""       # "no data", as before
        assert _amber_pixels(g.face) == 0
        g.feed([_reading(T + 1, float("nan"), STATUS_UNDERRANGE)])
        assert g.face.value is None and g.face.flag == "Underrange"
        assert _amber_pixels(g.face) > 10
        g.feed([_reading(T + 2, 1e-9)])
        assert g.face.value == 1e-9 and g.face.flag == ""
        g.feed([_reading(T + 3, float("nan"), STATUS_SENSOR_OFF)])
        g.remove_source(KEY)
        assert g.face.flag == ""                                # unrouted: cleared
    finally:
        g.close()
        g.deleteLater()


def test_a_bar_names_the_condition_in_its_slot_and_keeps_its_own_label(qapp):
    """Two gauges in the same condition (the case the word is for) stay told
    apart: the axis labels are the channels' names (what the axis really draws,
    after its 18-character cut), the word stands in amber in each bar's slot."""
    from ferrodac.ui._common import FLAG_COLOR
    from ferrodac.ui.panels import BarsPanel
    bars = BarsPanel()
    keys = ["tpg:COM7/ch1", "tpg:COM7/ch2"]
    for i, key in enumerate(keys, 1):
        bars.add_source(key, types.SimpleNamespace(name=f"CH{i} Pirani",
                                                   label=f"CH{i} Pirani"))

    def feed(t, *statuses):
        bars.feed([Reading("tpg:COM7", f"ch{i}", t, float("nan") if s else 1e-3, s)
                   for i, s in enumerate(statuses, 1)])

    def ticks():
        return [label for _, label in bars._view.plot.getAxis("bottom")._tickLevels[0]]

    try:
        feed(T, STATUS_SENSOR_OFF, STATUS_SENSOR_OFF)
        assert ticks() == ["CH1 Pirani", "CH2 Pirani"]
        assert bars._view.flag_words() == [(0.0, "Sensor off"), (1.0, "Sensor off")]
        item = bars._view._flag_items[0]
        assert item.textItem.defaultTextColor().name() == FLAG_COLOR

        feed(T + 1, STATUS_OK, STATUS_UNDERRANGE)       # one back in range
        assert ticks() == ["CH1 Pirani", "CH2 Pirani"]
        assert bars._view.flag_words() == [(1.0, "Underrange")]

        feed(T + 2, STATUS_FAILED, STATUS_OK)           # a failed read names nothing
        assert bars._view.flag_words() == []

        feed(T + 3, STATUS_UNDERRANGE, STATUS_OK)
        assert bars._view.flag_words() == [(0.0, "Underrange")]
        bars.remove_source(keys[0])                     # unrouted: its word goes too
        assert ticks() == ["CH2 Pirani"] and bars._view.flag_words() == []
    finally:
        bars.deleteLater()


def test_a_bar_without_a_value_leaves_the_others_scaled(qapp):
    """A flagged bar has no value (NaN). It must not reach the bar item as NaN:
    one NaN height stops pyqtgraph from autoranging, so every other bar would sit
    in a stale [-0.5, 0.5] view and look flat."""
    from ferrodac.ui.panels import BarsPanel
    bars = BarsPanel()
    for i in (1, 2):
        bars.add_source(f"tpg:COM7/ch{i}", types.SimpleNamespace(name=f"CH{i}",
                                                                 label=f"CH{i}"))
    try:
        bars.feed([Reading("tpg:COM7", "ch1", T, float("nan"), STATUS_UNDERRANGE),
                   Reading("tpg:COM7", "ch2", T, 40.0, STATUS_OK)])
        heights = np.asarray(bars._view._bars.opts["height"], dtype=float)
        assert np.isfinite(heights).all() and heights.tolist() == [0.0, 40.0]
        vb = bars._view.plot.getPlotItem().vb
        vb.autoRange()
        assert vb.viewRange()[1][1] >= 40.0             # the real bar is in view
        assert bars._view.flag_words() == [(0.0, "Underrange")]
    finally:
        bars.deleteLater()


def test_a_sources_card_shows_the_condition_instead_of_a_dash(qapp):
    from ferrodac.ui._common import FLAG_COLOR
    from ferrodac.ui.docks import SourceCard, SourcesPanel
    from ferrodac.ui.workspace import SourcePort
    port = SourcePort(KEY, "CH5 FullRange CC", "float", "mbar", "TPG 256 A", "device")
    card = SourceCard(port, "#4fc3f7", [], set(), lambda *a: None)
    try:
        # the dock's live tick hands each card the reading's status
        fake_dock = types.SimpleNamespace(_cards={KEY: card})
        SourcesPanel.update_live(fake_dock, {KEY: _reading(T, float("nan"),
                                                           STATUS_UNDERRANGE)})
        assert card.value_label.text() == "Underrange"
        assert f"color:{FLAG_COLOR}" in card.value_label.styleSheet()   # amber, a state
        SourcesPanel.update_live(fake_dock, {KEY: _reading(T + 1, float("nan"),
                                                           STATUS_FAILED)})
        assert card.value_label.text() == "—"
        assert "color:#4fc3f7" in card.value_label.styleSheet()        # its own colour
        card.set_live(2.5e-10, 0)
        assert card.value_label.text() == "2.500e-10 mbar"
    finally:
        card.deleteLater()
