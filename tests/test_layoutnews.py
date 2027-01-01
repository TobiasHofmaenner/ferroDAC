"""The sign "Changed since you opened it" (``core/layoutnews.py``): what of a difference between
the screen and the file is news, in which words, and what a chosen value needs on the screen."""

from __future__ import annotations

import json

import pytest

from ferrodac.core.layoutbase import safe_canonical
from ferrodac.core.layoutnews import news, shows
from ferrodac.core.layoutsave import Seen, asked_in, marks_of

CHART, GAUGE = "layout/panels[chart-1]/title", "layout/panels[gauge-1]/state/min+max"


def panel(pid, title="x", **state):
    return {"id": pid, "kind": pid.partition("-")[0], "title": title, "state": state}


def layout(*panels, **more):
    return {"panels": [*panels] or [panel("chart-1"), panel("chart-2"),
                                    panel("gauge-1", min=0.0, max=10.0)],
            "detectors": [], "processors": [], "routes": {"dev/a": ["chart-1"]},
            "default_sink": "chart-1", **more}


def changed(doc, *edits):
    doc = json.loads(json.dumps(doc))
    for edit in edits:
        edit(doc)
    return doc


def titled(n, text):
    return lambda d: d["panels"][n].update(title=text)


def says(screen, filed, *apart, opened=None):
    got = news(Seen("p", screen), safe_canonical(filed), opened, apart)
    assert not got or got.endswith(" by colleagues")
    return got[:-len(" by colleagues")]


@pytest.mark.parametrize("edits, text", [
    ((), ""),
    ((titled(0, "y"),), "1 value"),
    ((titled(0, "y"), titled(1, "y")), "2 values"),
    ((lambda d: d["panels"][2]["state"].update(min=1.0, max=5.0),), "1 value"),     # (one range)
    ((lambda d: d["routes"].update({"dev/a": ["chart-2"]}),), "1 value"),
    ((lambda d: d["panels"].append(panel("chart-7")),), "1 new chart"),
    ((lambda d: d["panels"].append(panel("chart-7")),
      lambda d: d["routes"].update({"dev/a": ["chart-1", "chart-7"]})), "1 new chart"),
    ((lambda d: d["panels"].append(panel("chart-7")),
      lambda d: d["routes"].update({"dev/a": ["chart-7"], "dev/b": ["chart-7"]})),
     "1 value and 1 new chart"),
    ((lambda d: d["panels"].pop(0), lambda d: d["routes"].clear()), "1 deleted chart"),
    ((lambda d: d["processors"].append({"id": "proc-1", "kind": "math", "state": {}}),
      lambda d: d["routes"].update({"dev/b": ["procin/proc-1"], "proc-1/y": ["chart-7"]}),
      lambda d: d["panels"].append(panel("chart-7"))), "1 new chart and 1 new processor"),
    ((lambda d: d["routes"].update({"dev/a": "chart-1"}),), "1 value"),         # (damaged)
    ((lambda d: d["panels"].pop(1), titled(0, "y")), "1 value and 1 deleted chart"),
    ((lambda d: d["panels"].extend([panel("gauge-7"), panel("gauge-8"), panel("cursor-1")]),
      lambda d: d["panels"].pop(1), titled(0, "y")),
     "1 value, 2 new gauges, 1 new trend cursor and 1 deleted chart"),
    # what nobody is asked about is no news either
    ((lambda d: d["panels"].reverse(),), ""),
    ((lambda d: d.update(default_sink="chart-2"),), ""),
])
def test_what_others_have_changed(edits, text):
    assert says(layout(), changed(layout(), *edits)) == text


def test_what_is_asked_about_is_left_to_the_other_chip():
    filed = changed(layout(), titled(0, "y"), titled(1, "y"),
                    lambda d: d["panels"][2]["state"].update(max=5.0))
    assert says(layout(), filed) == "3 values"
    assert says(layout(), filed, CHART) == "2 values"
    assert says(layout(), filed, CHART, GAUGE, "layout/panels[chart-2]") == ""
    gone = changed(layout(), lambda d: d["panels"].pop(2))
    assert says(layout(), gone) == "1 deleted gauge"
    assert says(layout(), gone, "layout/panels[gauge-1]") == ""


def test_what_the_app_did_not_show_from_the_start():
    """An item that this version does not know, a value that it reads as another one: opening
    the layout again would not change that."""
    file = changed(layout(), lambda d: d["panels"].append(panel("hologram-1")),
                   lambda d: d["panels"][0].update(state={"lines": 3}))
    opened = safe_canonical(file), Seen("p", layout())
    assert says(layout(), file) and says(layout(), file, opened=opened) == ""
    assert says(layout(), changed(file, titled(1, "y")), opened=opened) == "1 value"
    # … and that one is news as soon as it is another one
    assert says(layout(), changed(file, lambda d: d["panels"][0].update(state={"lines": 4})),
                opened=opened) == "1 value"


def test_a_file_that_cannot_be_read_is_no_news():
    assert news(Seen("p", layout()), None) == ""


@pytest.mark.parametrize("edit, places, there", [
    (titled(0, "y"), [CHART], False),
    (titled(0, "y"), ["layout/panels[chart-2]/title"], True),       # (a colleague's: the sign)
    (titled(0, "y"), ["layout/panels[chart-2]/title", CHART], False),
    (lambda d: d["panels"][2]["state"].update(min=1.0), [GAUGE], False),
    (lambda d: d["panels"].pop(0), ["layout/panels[chart-1]"], False),
    (titled(0, "y"), ["layout/panels[chart-1]"], True),             # (kept: it is there)
    (lambda d: None, [CHART, GAUGE, "layout/panels[chart-1]"], True),
    (lambda d: None, ["layout/panels[chart-9]/title"], True),       # (gone from both)
    (lambda d: None, [""], True),                                   # (the whole layout)
])
def test_whether_the_screen_has_what_was_chosen(edit, places, there):
    doc = {"version": 1, "layout": changed(layout(), edit)}
    assert shows(Seen("p", layout()), doc, places) is there


# --- the questions a screen knows -------------------------------------------------------------------

def mark(field, *values):
    return {"field": field, "base": "x", "in_force": values[0],
            "values": [{"value": v, "by": "", "bench": "", "at": ""} for v in values]}


def test_a_question_that_was_decided_is_none():
    """For a moment it stands in the file with the one value that was chosen. The next save of
    a screen that took it for a question would say that it was answered once more."""
    asked, done = mark(CHART, "a", "b"), mark(GAUGE, "a")
    doc = {"layout": layout(), "_conflicts": [asked, done, "damaged", {"field": "no values"}]}
    assert marks_of(doc) == (asked, done, {"field": "no values"})
    seen = Seen.of("p", layout(), marks_of(doc))
    assert seen.marks == asked_in(doc) == (asked, {"field": "no values"})
    assert seen.without([CHART]).marks == ({"field": "no values"},)
    assert seen.without([GAUGE]) == seen
