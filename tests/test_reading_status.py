"""The Reading.status vocabulary (core/reading.py): 0 is a measurement, 1 a failed
read, 2 a value the instrument flags invalid, and named codes for the conditions
an instrument reports (underrange, sensor off, …) that displays show as a word
(the UI side: test_reading_status_ui.py)."""

import numpy as np
import pytest

from ferrodac.core import reading as rd

NAMED = {
    rd.STATUS_UNDERRANGE: "Underrange",
    rd.STATUS_OVERRANGE: "Overrange",
    rd.STATUS_SENSOR_OFF: "Sensor off",
    rd.STATUS_SENSOR_ERROR: "Sensor error",
    rd.STATUS_NO_SENSOR: "No sensor",
    rd.STATUS_IDENT_ERROR: "Ident error",
}


def test_the_generic_codes_keep_their_meaning():
    assert (rd.STATUS_OK, rd.STATUS_FAILED, rd.STATUS_INVALID) == (0, 1, 2)
    assert rd.Reading("d", "s", 0.0, 1.0).status == rd.STATUS_OK


def test_named_codes_are_distinct_and_collide_with_no_generic_code():
    assert len(set(NAMED)) == len(NAMED)
    assert not set(NAMED) & {rd.STATUS_OK, rd.STATUS_FAILED, rd.STATUS_INVALID}


@pytest.mark.parametrize("code, text", sorted(NAMED.items()))
def test_status_text_names_each_instrument_condition(code, text):
    assert rd.status_text(code) == text
    assert rd.status_text(np.int64(code)) == text        # a numpy int from a driver


@pytest.mark.parametrize("status", [0, 1, 2, 3, 9, 16, -1, 10**30, True, False])
def test_status_text_is_empty_for_a_value_a_generic_failure_or_an_unknown_code(status):
    assert rd.status_text(status) == ""


@pytest.mark.parametrize("junk", [None, "x", float("nan"), float("inf"), object()])
def test_status_text_never_raises(junk):
    assert rd.status_text(junk) == ""
