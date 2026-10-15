"""Strict OCR number parsing (AVD-3).

The old parser deleted spaces and took the first partial regex match, so a broken
read published a wrong number at status 0: '1.2E-5' read 1.2, '1,5' read 15, a
typographic minus was dropped, '12 34' read 1234. parse_number accepts exactly one
well-formed number and otherwise says why not; a failed parse goes through the
detector's failure policy.
"""

import math

import pytest

from ferrodac.vision import detector as D
from ferrodac.vision.ocr import _whitelist_filter


@pytest.mark.parametrize("text, expected", [
    ("1.2E-5", 1.2e-5),
    ("\u221212.5", -12.5),                    # U+2212 MINUS SIGN
    ("\uff11\uff12\uff0e\uff15", 12.5),      # fullwidth 12.5
    ("\uff11\uff12\uff13", 123.0),            # fullwidth 123
    ("+1.00E+03 mbar", 1000.0),
    ("23.4 C", 23.4),
    ("25.0 sec", 25.0),                       # a unit's e is not an exponent
    ("25.0sec", 25.0),
    ("70 eV", 70.0),
    ("23.4 degC", 23.4),
    ("1e3", 1000.0),
    ("1,5", 1.5),
    (".5", 0.5),
    ("5.", 5.0),
])
def test_parse_accepts(text, expected):
    value, reason = D.parse_number(text)
    assert value == expected
    assert reason == ""


@pytest.mark.parametrize("text", [
    "12 34", "1.2-5", "1.2E-", "1,234", "12.3.4", "1.2,3", "", "OL", "--",
    "1.2E", "7e",                             # an exponent glued on, nothing after it
    "E-01", "E5",                             # an error code, not -1 / 5
    "10\u2075", "2.5\u00d710\u2075",        # superscript digits never fuse (105)
])
def test_parse_rejects(text):
    value, reason = D.parse_number(text)          # decimal='auto'
    assert value is None
    assert isinstance(reason, str) and reason


def test_parse_explicit_separators():
    assert D.parse_number("1,234.5", decimal=".") == (1234.5, "")
    assert D.parse_number("1.234,5", decimal=",") == (1234.5, "")
    assert D.parse_number("1,5", decimal=",") == (1.5, "")
    # the explicit modes still refuse what does not fit them
    assert D.parse_number("1,5", decimal=".")[0] is None      # not a thousands group
    assert D.parse_number("1.5", decimal=",")[0] is None
    assert D.parse_number("1,234", decimal="auto")[1].startswith("ambiguous comma")


def test_whitelist_filter_breaks_tokens():
    assert _whitelist_filter("1.2E-5", "0123456789.-") == "1.2 -5"


_FLOAT = D.WHITELIST_PRESETS["float"]


@pytest.mark.parametrize("text, filtered, expected", [
    ("\u221212.5", "-12.5", -12.5),                    # U+2212 MINUS SIGN
    ("\uff0d12.5", "-12.5", -12.5),                    # fullwidth hyphen-minus
    ("\u201312.5", "-12.5", -12.5),                    # en dash
    ("\uff11\uff12\uff0e\uff15", "12.5", 12.5),        # fullwidth 12.5
    ("12\uff0c5", "12,5", 12.5),                       # fullwidth comma
])
def test_whitelist_filter_normalises_before_blanking(text, filtered, expected):
    """The engine filters, then parses. The filter must normalise first, or it blanks
    a typographic minus (reading -12.5 as 12.5) or a fullwidth digit before
    parse_number ever sees it."""
    assert _whitelist_filter(text, _FLOAT) == filtered
    assert D.parse_number(_whitelist_filter(text, _FLOAT)) == (expected, "")


def test_detector_reads_typographic_minus_through_the_engine_filter():
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1))
    raw = _whitelist_filter("\u221212.5", det.whitelist)
    assert det._finalize(*det._parse_raw(raw)) == (-12.5, 0)


def test_superscript_unit_exponent_fails_safe():
    """A unit's superscript digit is split off as an ASCII one ('m\u00b3' -> 'm 3'), so
    the read fails instead of guessing which digits belong to the value."""
    value, reason = D.parse_number(_whitelist_filter("12.5 m\u00b3", _FLOAT))
    assert value is None and reason


def test_unit_e_through_the_engine_filter():
    """The float preset keeps e/E for exponents, so the DNN engine's filter turns
    '25.0 sec' into '25.0 e': that lone e is a unit letter, not a broken exponent."""
    assert _whitelist_filter("25.0 sec", _FLOAT) == "25.0 e"
    assert D.parse_number(_whitelist_filter("25.0 sec", _FLOAT)) == (25.0, "")
    assert D.parse_number(_whitelist_filter("70 eV", _FLOAT)) == (70.0, "")
    assert D.parse_number(_whitelist_filter("1.2E-5", _FLOAT)) == (1.2e-5, "")
    assert D.parse_number(_whitelist_filter("1.2E", _FLOAT))[1] == "broken exponent"


def test_whitelist_filter_without_whitelist_keeps_the_text():
    """Text / bool detectors (empty whitelist) publish what the engine read."""
    assert _whitelist_filter(" \u221212.5 \u2103 ", "") == "\u221212.5 \u2103"


def test_legacy_preset_upgraded_custom_kept():
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1),
                     whitelist="0123456789.-")
    assert det.whitelist == "0123456789.,+-eE"
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1),
                     parse_as="int", whitelist="0123456789-")
    assert det.whitelist == "0123456789.,+-"
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1),
                     whitelist="0123456789")
    assert det.whitelist == "0123456789"                      # custom: kept


def test_failed_parse_publishes_nan_status_1():
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1), on_fail="nan")
    value, status = det._finalize(*det._parse_raw("1.2-5"))
    assert math.isnan(value) and status == 1
    assert det.last_reason                                   # the dialog shows why


def test_int_mode_rounds():
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1), parse_as="int")
    assert det._finalize(*det._parse_raw("12.6")) == (13.0, 0)


def test_decimal_is_a_saved_config_field():
    assert "decimal" in D.CONFIG_FIELDS
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1))
    assert det.decimal == "auto"                             # old layouts load this
    det = D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1), decimal=",")
    assert det._parse_raw("1,234") == (1.234, True)
    assert det.last_reason == ""
    with pytest.raises(ValueError):
        D.Detector(id="d", name="n", sink_key="s", roi=(0, 0, 1, 1), decimal=";")


def test_dialog_round_trips_decimal(make_window):
    """The text-detection dialog offers the separator, saves it and restores it."""
    from ferrodac.ui.docks import ImageConfigDialog

    w = make_window()
    dlg = ImageConfigDialog(w.dashboard, "cam")
    try:
        assert dlg._gather()["decimal"] == "auto"
        det = D.Detector(id="det1", name="P", sink_key="cam", roi=(0, 0, 4, 4),
                         decimal=",")
        with w.dashboard._det_lock:                      # no CVRunner thread
            w.dashboard._detectors["det1"] = det
        dlg._reload_list()
        dlg._on_select(0)
        assert dlg._decimal.currentData() == ","
        assert dlg._current_detector().decimal == ","
        dlg._type.setCurrentIndex(dlg._type.findData("text"))
        assert not dlg._decimal.isEnabled()              # numeric types only
    finally:
        dlg._timer.stop()
        dlg.deleteLater()


def test_old_layout_detector_loads_with_defaults_and_upgraded_preset(make_window,
                                                                    monkeypatch):
    """A layout saved before the decimal field and the new presets still loads: the
    detector reads with decimal='auto' and its legacy float preset is upgraded; the
    re-exported layout carries the new field."""
    w = make_window()
    dash = w.dashboard
    monkeypatch.setattr(dash, "_ensure_cv", lambda: None)   # no CVRunner thread
    dash.import_layout({"detectors": [{
        "id": "det1", "name": "P", "sink": "cam", "roi": [0, 0, 4, 4],
        "parse_as": "float", "whitelist": "0123456789.-"}]})
    det = dash.detector("det1")
    assert det.decimal == "auto"
    assert det.whitelist == "0123456789.,+-eE"
    (entry,) = dash.export_layout()["detectors"]
    assert entry["decimal"] == "auto"
