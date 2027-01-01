"""The ids of new panels, detectors and processors: no two benches make the same one.

Up to 1.4.6 every bench counted for itself, so two that worked on one layout both made a
"chart-3" (what a merge does about that: test_sharedstate_ids.py). What an older version
made keeps its id for ever, what a user reads is still counted, and what the app makes
by itself on every bench is the same thing on all of them.
"""

from __future__ import annotations

import importlib
import json
import re

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

from sharedstate_files import RGA, asked, layout, merged, panel  # noqa: E402

from tests.fleet import releases  # noqa: E402
from tests.harness import fleet  # noqa: E402

pytestmark = pytest.mark.ui

SPECTRUM = RGA + "/spectrum"
OLD = {
    "panels": [{"id": "chart-1", "kind": "chart", "title": "Chart 1"},
               {"id": "image-7", "kind": "image", "title": "Camera"},
               {"id": "chart-17", "kind": "chart", "title": "Chart 17"}],
    "detectors": [{"id": "det4", "name": "Display", "sink": "image-7", "roi": [0, 0, 9, 9]}],
    "processors": [{"kind": "cursor", "id": "cur2", "input": SPECTRUM, "state": {"mz": 18.0}},
                   {"kind": "gas", "id": "gas3", "input": SPECTRUM, "state": {}}],
    "routes": {"cv/det4": ["chart-1"], "cur/cur2": ["chart-17"], "gas/gas3/N2": ["chart-17"]},
}


@pytest.fixture
def bench(qapp, monkeypatch):
    """bench(layout, package) -> the dashboard of a new bench with that layout open."""
    made = []

    def new(shown=None, package="ferrodac"):
        core, ui = (importlib.import_module(f"{package}.{name}")
                    for name in ("core.manager", "ui.workspace"))
        engine = importlib.import_module(f"{package}.core.engine").Engine()
        manager = core.DeviceManager([], engine=engine, registry=None)
        dash = ui.Dashboard(ui.WorkspaceArea(), engine, manager)
        monkeypatch.setattr(dash, "_ensure_cv", lambda: None)       # reads no picture here
        made.append(dash)
        dash.import_layout(json.loads(json.dumps(shown or {})))
        assert dash.restore_problems() == []
        return dash
    yield new
    for dash in made:
        dash.shutdown()


def _add_all(dash):
    """One of each, as the menus and the camera view add them."""
    image = dash.add_panel("image")
    return [image, dash.add_panel("chart"), dash.add_detector(image, "Display", (0, 0, 9, 9)),
            dash.add_cursor(SPECTRUM, 18.0), dash.add_processor("gas")]


def _ids(shown):
    return {what: [x["id"] for x in shown[what]] for what in ("panels", "detectors", "processors")}


def _titles(dash):
    return [p.title for p in dash.panels()]


def _file(dash):
    return {**layout(), "layout": dash.export_layout()}


def _source(dash, key, dtype="float", unit=""):
    from ferrodac.ui.workspace import SourcePort
    dash._sources[key] = SourcePort(key, key, dtype, unit, "RGA", "device")


# --- new ones -------------------------------------------------------------------------------------

def test_two_benches_never_make_the_same_id(bench):
    a, b = _add_all(bench(OLD)), _add_all(bench(OLD))
    assert len({*a, *b}) == 10
    for made in a + b:
        # part of a file name, of a data key ("cur/<id>") and of a dock's name
        assert re.fullmatch(r"(image-|chart-|det|cur|gas)u[0-9a-f]{10}", made), made


def test_what_is_there_keeps_its_id(bench):
    dash = bench(OLD)
    _add_all(dash)
    shown = dash.export_layout()
    for what, ids in _ids(OLD).items():
        assert _ids(shown)[what][:len(ids)] == ids
    for source, sinks in OLD["routes"].items():
        assert shown["routes"][source] == sinks
    again = bench(shown).export_layout()                # and a new one does from now on
    assert _ids(again) == _ids(shown) and again["routes"] == shown["routes"]


# --- what a user reads ----------------------------------------------------------------------------

def test_the_titles_are_counted(bench):
    dash = bench()
    dash.add_first_chart()
    dash.add_panel("chart")
    dash.add_panel("gauge")
    assert _titles(dash) == ["Chart 1", "Chart 2", "Gauge 3"]
    dash = bench(dash.export_layout())                  # opened again: it goes on
    last = dash.add_panel("chart")
    assert _titles(dash)[-1] == "Chart 4"
    dash.panel(last).title = "Pressure"                 # one that has a name still counts
    dash.add_panel("chart")
    assert _titles(dash)[-1] == "Chart 5"
    dash = bench(OLD)                                   # never a title that is there already
    dash.add_panel("chart")
    dash.add_panel("chart", title="Mine")
    assert _titles(dash)[-2:] == ["Chart 18", "Mine"]


def test_a_title_can_be_anything(bench):
    """A layout may come from a colleague's editor: a number, "Chart ²", none at all."""
    dash = bench({"panels": [{"id": f"chart-{i}", "kind": "chart", "title": t}
                             for i, t in enumerate(("Chart ²", "Chart ", "", 12, None))]})
    dash.add_panel("chart")
    assert _titles(dash)[-1] == "Chart 6"


def test_a_processor_is_listed_with_a_short_number(bench):
    def names(dash):
        return [dash._sinks[dash.processor_input_key(p["id"])].name
                for p in dash.export_layout()["processors"]]
    dash = bench(OLD)
    for _ in range(3):
        dash.add_processor("gas")
    want = ["Trend cursor 2 input", "Gas composition 3 input", "Gas composition 1 input",
            "Gas composition 2 input", "Gas composition 4 input"]
    assert names(dash) == want
    # two never have one name, also where an older version added the last
    shown = dash.export_layout()
    shown["processors"] = shown["processors"][2:] + shown["processors"][:2]
    assert len(set(names(bench(shown)))) == len(want)


# --- what the app makes by itself, on every bench -------------------------------------------------

def _opened_on_two(start, a, b):
    """The merge of what two benches made of one layout."""
    got = merged(_file(start) if start is not None else None, _file(a), _file(b))
    assert asked(got) == {}
    return got["layout"]


def test_the_first_chart_of_a_new_project_is_one_chart(bench):
    a, b = bench(), bench()
    a.add_first_chart()
    b.add_first_chart()
    assert _ids(_opened_on_two(None, a, b))["panels"] == ["chart-1"]


def test_charts_added_on_two_benches_are_two(bench):
    start, a, b = bench(OLD), bench(OLD), bench(OLD)
    made = {}
    for dash, source in ((a, "rga/n2"), (b, "rga/h2o")):
        _source(dash, source)
        made[source] = dash.add_panel("chart")
        dash.set_route(source, made[source], True)
    both = _opened_on_two(start, a, b)
    assert set(_ids(both)["panels"]) == {*_ids(OLD)["panels"], *made.values()}
    for source, chart in made.items():
        assert both["routes"][source] == [chart]


def test_the_analysis_of_a_composition_panel_is_one_analysis(bench):
    shown = layout(panel("composition", 2, "Gases"))["layout"]
    shown["default_sink"] = None
    start, a, b = bench(shown), bench(shown), bench(shown)
    for dash in (a, b):
        _source(dash, SPECTRUM, "trace")
        dash.set_route(SPECTRUM, "composition-2", True)
    both = _opened_on_two(start, a, b)
    assert len(both["processors"]) == 1
    # Fed from elsewhere, it is somebody's own analysis: a new one does not replace it.
    own = both["processors"][0]["id"]
    _source(a, "other/spectrum", "trace")
    a.processor(own).bind_input("other/spectrum")
    a.panel("composition-2").add_source(SPECTRUM, a._sources[SPECTRUM])
    assert a.processor(own).input_key == "other/spectrum"
    assert [p.input_key for p in a._processors.values()] == ["other/spectrum", SPECTRUM]


def test_the_chart_for_a_second_quantity_is_one_chart(qapp, bench):
    """A chart shows one quantity. Where a merge has left two in it, every bench that
    opens the layout moves the second one to a chart of its own, and calls it the same:
    the first two that save the layout are not asked which title it should have."""
    shown = layout(panel("chart", 1, "Chart 1"),
                   routes={"g/p": ["chart-1"], "g/u": ["chart-1"]})["layout"]
    start, a, b = bench(shown), bench(shown), bench(shown)
    for dash in (a, b):
        for _ in range(2):                              # twice: it is there already then
            for key, unit in (("g/p", "mbar"), ("g/u", "V")):
                _source(dash, key, unit=unit)
                dash.set_route(key, "chart-1", True)
            qapp.processEvents()
        assert _titles(dash) == ["Chart 1", "Chart 1 (V)"]
    both = _opened_on_two(start, a, b)
    assert [p["title"] for p in both["panels"]] == ["Chart 1", "Chart 1 (V)"]
    assert both["routes"] == {"g/p": ["chart-1"], "g/u": [both["panels"][1]["id"]]}


# --- the versions in use --------------------------------------------------------------------------

@pytest.mark.parametrize("version", fleet.RELEASES)
def test_a_released_version_works_with_the_new_ids(bench, version):
    """It opens the layout, writes it with the same ids, and what it adds itself, counted
    as ever, does not get an id that is there."""
    try:
        releases.load(version)
    except fleet.Unavailable as why:
        pytest.skip(str(why))
    dash = bench(OLD)
    chart = _add_all(dash)[1]
    dash.set_route("rga/n2", chart, True)
    shown = dash.export_layout()
    old = bench(shown, "ferrodac_v" + version.replace(".", "_"))
    assert (got := old.export_layout())["routes"] == shown["routes"]
    assert _ids(got) == _ids(shown)
    assert _add_all(old) == ["image-18", "chart-19", "det5", "cur3", "gas4"]
