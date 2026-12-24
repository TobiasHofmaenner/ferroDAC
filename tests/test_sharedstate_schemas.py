"""The schemas of a project's files (``core/sharedstate/schema_*.py``), case by case, and
that they still fit the app: a panel that gets a new setting, a new kind of panel or a
changed default fails here until the schema knows it.

The files the released versions wrote are merged in test_sharedstate_golden.py.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import random
import struct
import time

import pytest
from sharedstate_files import (
    ANNA,
    BOB,
    GAUGE,
    RGA,
    SUPPLY,
    asked,
    bytes_of,
    cursor,
    file_of,
    gas,
    items,
    layout,
    merged,
    panel,
)

from ferrodac.core import arrangement, channelcolors
from ferrodac.core.sharedstate import follow_ids, merge_file, schema_layout, schema_project
from ferrodac.core.sharedstate.schema_procedures import to_switch_off
from ferrodac.core.sharedstate.types import MISSING, REST, Record, Silent, Value

CH1, CH2, CH3 = (f"{GAUGE}/ch{n}" for n in (1, 2, 3))
SPECTRUM = RGA + "/spectrum"


def by(side, version):
    return dataclasses.replace(side, version=version)


# --- the settings of a panel ----------------------------------------------------------------

def test_two_settings_of_one_panel_are_no_question():
    base = layout(panel("chart", 1, "P", {"ylabel": "p", "show_sigma": False, "sigma_k": 1.0}))
    ours = layout(panel("chart", 1, "Pressure", {"ylabel": "p", "show_sigma": False,
                                                "sigma_k": 1.0, "logy": True}))
    theirs = layout(panel("chart", 1, "P", {"ylabel": "p / mbar", "show_sigma": True,
                                            "sigma_k": 2.0}))
    got = merged(base, ours, theirs)
    assert items(got)["chart-1"] == {
        "id": "chart-1", "kind": "chart", "title": "Pressure", "state": {
            "ylabel": "p / mbar", "show_sigma": True, "sigma_k": 2.0, "logy": True}}
    assert not asked(got)


@pytest.mark.parametrize("kind, was, anna, bob, label", [
    ("gauge", {"min": 0.0, "max": 1000.0}, {"min": 1.0}, {"max": 500.0}, "range"),
    ("gauge", {"step": 0.0, "decimals": 1}, {"step": 50.0}, {"decimals": 0}, "scale"),
    ("slider", {"min": 0.0, "max": 30.0, "step": 0.5, "unit": "V"}, {"unit": "mV"},
     {"max": 24.0}, "range, step and unit"),
    ("chart", {"show_sigma": False, "sigma_k": 1.0}, {"sigma_k": 2.0}, {"show_sigma": True},
     "uncertainty band")])
def test_settings_that_make_sense_together_only_are_one(kind, was, anna, bob, label):
    base, ours, theirs = (layout(panel(kind, 2, "X", {**was, **more}))
                          for more in ({}, anna, bob))
    got = merged(base, ours, theirs)
    word = schema_layout.WORDS[kind]
    assert asked(got) == {f'{word} "X" > {label}': [{**was, **anna}, {**was, **bob}]}
    assert items(got)[f"{kind}-2"]["state"] == {**was, **bob}, "all of the newer, no mixture"


def test_where_a_control_stands_is_no_question_and_fits_its_range():
    def slider(pos, top):
        return layout(panel("slider", 1, "U", {"pos": pos, "min": 0.0, "max": top, "step": 0.5,
                                               "unit": "V"}))
    assert items(merged(slider(0, 30.0), slider(4, 30.0), slider(9, 30.0)))["slider-1"][
        "state"]["pos"] == 9
    # Anna changed the range, and 4 of its steps; Bob only moved it, in the old one
    got = merged(slider(0, 30.0), slider(4, 60.0), slider(50, 30.0))
    assert items(got)["slider-1"]["state"] == {"pos": 4, "min": 0.0, "max": 60.0, "step": 0.5,
                                               "unit": "V"}
    toggles = [layout(panel("toggle", 1, "HV", {"on": on, "label": "On"}))
               for on in (False, True, False)]
    assert not asked(merged(toggles[0], toggles[1], layout(
        panel("toggle", 1, "High voltage", {"on": False, "label": "On"}))))


def test_a_setting_that_is_filled_in_by_the_app_is_no_edit():
    """An old layout has no state; the first save writes all of it."""
    bare = panel("gauge", 1, "P")
    full = {"min": 0.0, "max": 100.0, "step": 0.0, "decimals": 1, "zones": "", "marker": None}
    got = merged(layout(bare), layout({**bare, "state": full}),
                 layout({**bare, "state": {**full, "max": 5.0}}))
    assert items(got)["gauge-1"]["state"]["max"] == 5.0 and not asked(got)
    assert "gauge-1" not in items(merged(layout(bare), layout({**bare, "state": full}),
                                         layout())), "nor against a deletion"


def test_the_settings_of_an_unknown_kind_are_one_value():
    base, ours, theirs = (layout(panel("radar", 1, "R", {"a": a, "b": b}))
                          for a, b in ((1, 1), (2, 1), (1, 2)))
    got = merged(base, ours, theirs)
    assert asked(got) == {'Panel "R" > settings': [{"a": 2, "b": 1}, {"a": 1, "b": 2}]}


# --- one id, made on two benches ---------------------------------------------------------------

def test_two_new_charts_with_one_id_stay_with_all_that_refers_to_them():
    first = panel("chart", 1, "P")
    base = layout(first)
    ours = layout(first, panel("chart", 2, "Water"), panel("slider", 3, "U"),
                  routes={CH1: ["chart-2"], "ui/slider-3": [SUPPLY + "#voltage"]})
    theirs = layout(first, panel("chart", 2, "Speed"), panel("slider", 3, "I"),
                    panel("group", 4, "Box"), panel("chart", 5, "In it", group="group-4"),
                    routes={CH2: ["chart-2", "chart-5"], "ui/slider-3": [SUPPLY + "#current"],
                            CH3: ["chart-2"]},
                    panel_order={"chart-2": [CH3, CH2]},
                    arrangement={"format": 1, "areas": {"top": {"size": 1.0, "node": {
                        "tabs": ["chart-2", "slider-3"], "current": "chart-2"}}},
                        "groups": {"group-4": {}}, "shared_by": "beta",
                        "shared_at": "2026-12-24T10:00:00Z"})
    got = merged(base, ours, theirs)
    by_title = {p["title"]: p["id"] for p in got["layout"]["panels"]}
    new_chart, new_slider = by_title["Speed"], by_title["I"]
    assert by_title["Water"] == "chart-2" and by_title["U"] == "slider-3", "Anna was first"
    assert new_chart.startswith("chart-u") and new_slider.startswith("slider-u")
    assert got["layout"]["routes"] == {
        CH1: ["chart-2"], "ui/slider-3": [SUPPLY + "#voltage"],
        CH2: sorted(["chart-5", new_chart]), CH3: [new_chart],
        f"ui/{new_slider}": [SUPPLY + "#current"]}
    assert got["panel_order"] == {new_chart: [CH3, CH2]}
    assert got["arrangement"]["areas"]["top"]["node"] == {
        "tabs": [new_chart, new_slider], "current": new_chart}
    assert not asked(got)


def test_a_group_a_reading_and_its_camera_that_were_all_made_twice():
    def bench(title, sink):
        return layout(
            panel("group", 1, title), panel("image", 2, title, group="group-1"),
            detectors=[{"id": "det1", "name": title, "sink": "image-2", "roi": [1, 2, 3, 4],
                        "engine": "general", "parse_as": "float"}],
            routes={"cv/det1": [sink]})
    got = merged(layout(), bench("A", CH1.replace("/", "#")), bench("B", CH2.replace("/", "#")))
    boxes = {p["title"]: p["id"] for p in got["layout"]["panels"] if p["kind"] == "group"}
    views = {p["title"]: p for p in got["layout"]["panels"] if p["kind"] == "image"}
    readings = {r["name"]: r for r in got["layout"]["detectors"]}
    assert all(len(d) == 2 for d in (boxes, views, readings))
    for title in "AB":
        assert views[title]["group"] == boxes[title]
        assert readings[title]["sink"] == views[title]["id"]
    assert {k for k in got["layout"]["routes"]} == {f"cv/{r['id']}" for r in readings.values()}


def test_trend_cursors_are_told_apart_by_their_mass():
    """Every cursor of a bench reads the same spectrum, and most end in the same chart:
    so a common source says nothing (against rule 6 of the first design)."""
    def bench(*cursors):
        return layout(panel("chart", 1, "Trend"), processors=cursors, routes={
            SPECTRUM: [f"procin/{c['id']}" for c in cursors],
            **{f"cur/{c['id']}": ["chart-1"] for c in cursors}})
    got = merged(bench(), bench(cursor(1, 18.0, "Water")), bench(cursor(1, 28.0, "N2")))
    ids = {p["state"]["name"]: p["id"] for p in got["layout"]["processors"]}
    assert ids["Water"] == "cur1" and ids["N2"].startswith("curu")
    assert got["layout"]["routes"] == {
        SPECTRUM: sorted(f"procin/{i}" for i in ids.values()),
        "cur/cur1": ["chart-1"], f"cur/{ids['N2']}": ["chart-1"]}
    got = merged(bench(), bench(cursor(1, 18.0, "Water")), bench(cursor(1, 18.0, "H2O")))
    assert len(got["layout"]["processors"]) == 1, "the same mass: one cursor, and its name"
    assert asked(got) == {'Trend cursor "Water" > name': ["Water", "H2O"]}


def test_a_spectrum_has_one_gas_analysis():
    """The app makes it by itself, on every bench that opens a gas composition."""
    def bench(**more):
        return layout(panel("composition", 1, "Gases"), panel("bars", 2, "Bars"),
                      processors=[gas(1, **more)],
                      routes={SPECTRUM: ["composition-1", "procin/gas1"],
                              "gas/gas1/H2O": ["bars-2"]})
    got = merged(layout(), bench(), bench(sparsity=0.5))
    assert [p["state"]["sparsity"] for p in got["layout"]["processors"]] == [0.5]
    got = merged(bench(), bench(mc=128), bench(sparsity=0.5))
    (label, values), = asked(got).items()
    assert label == 'Gas analysis "gas1" > settings' and len(values) == 2


def test_a_gas_analysis_that_only_the_app_made_is_no_answer():
    """Anna only opened a gas composition, Bob set it up: nobody disagrees."""
    def bench(*made):
        return layout(panel("composition", 1, "Gases"), processors=made,
                      routes={SPECTRUM: ["composition-1", *(["procin/gas1"] if made else [])]})
    for ours, theirs in ((gas(1), gas(1, sparsity=0.5)), (gas(1, sparsity=0.5), gas(1))):
        got = merged(bench(), bench(ours), bench(theirs))
        assert [p["state"]["sparsity"] for p in got["layout"]["processors"]] == [0.5]
        assert not asked(got)
    got = merged(bench(), bench(gas(1, mc=128)), bench(gas(1, sparsity=0.5)))
    assert len(asked(got)) == 1, "but two that people made are"
    # settings that somebody put back to those of a new one are an edit all the same
    got = merged(bench(gas(1, mc=128)), bench(gas(1)), bench(gas(1, mc=128)))
    assert got["layout"]["processors"] == [gas(1)]


def test_a_renamed_panel_is_renamed_in_the_window_state_the_old_versions_read():
    """1.4.0 to 1.4.2 know no arrangement: they put a panel where ``dock`` has its name."""
    def blob(*names):
        out = b"\0\0\0\xff"
        for n in names:
            raw = f"panel::{n}".encode("utf-16-be")
            out += b"\xfb" + struct.pack(">I", len(raw)) + raw + b"\1"
        return base64.b64encode(out).decode("ascii")
    chart = [panel("chart", 1, "P")]
    ours = layout(*chart, panel("chart", 2, "A"), routes={CH1: ["chart-2"]},
                  dock={"geometry": "", "workspace": blob("chart-1")})
    theirs = layout(*chart, panel("chart", 2, "B"), panel("chart", 20, "C"),
                    routes={CH2: ["chart-2"]},
                    dock={"geometry": "x", "workspace": blob("chart-1", "chart-2", "chart-20")})
    got = merged(layout(*chart), ours, theirs)
    new = next(p["id"] for p in got["layout"]["panels"] if p["title"] == "B")
    assert new != "chart-2"
    assert got["dock"] == {"geometry": "x", "workspace": blob("chart-1", new, "chart-20")}


# --- routes and deletions -------------------------------------------------------------------------

@pytest.mark.parametrize("kind, sink, label", [
    ("gauge", "gauge-1", 'Gauge "X" > channel'),
    ("specwf", "specwf-1", 'Spectrum + waterfall "X" > channel'),
    ("image", "image-1", 'Camera view "X" > channel'),
    ("chart", SUPPLY + "#voltage", 'Output "voltage" of Supply > controlled by')])
def test_an_input_with_room_for_one_channel_asks_which(kind, sink, label):
    x = panel(kind, 1, "X")
    devices = [{"uuid": SUPPLY, "friendly": "Supply"}]
    base, ours, theirs = (layout(x, routes={source: [sink]}) | {"devices": devices}
                          for source in (CH1, CH2, CH3))
    got = merged(base, ours, theirs)
    assert asked(got) == {label: [CH2, CH3]}
    assert got["layout"]["routes"] == {CH3: [sink]}


def test_every_input_with_room_for_one_channel_is_known(qapp):
    """The app keeps the last of two and says nothing. Procedures' inputs ("proc/...")
    are not in a layout."""
    from ferrodac.ui.panels import PANEL_TYPES
    for kind, (_, cls) in PANEL_TYPES.items():
        assert schema_layout._takes_one(f"{kind}-7") == bool(getattr(cls, "single_bind", False)), \
            f"{kind}: _ONE_SOURCE in schema_layout.py"
    assert schema_layout._takes_one("procin/cur1") and schema_layout._takes_one(SUPPLY + "#u")


def test_a_deleted_chart_that_got_a_curve_stays_with_all_its_curves():
    chart, other = panel("chart", 1, "P"), panel("chart", 2, "Q")
    base = layout(chart, other, routes={CH1: ["chart-1"]}, panel_order={"chart-1": [CH1]})
    ours = layout(other)
    theirs = layout(chart, other, routes={CH1: ["chart-1"], CH2: ["chart-1"]},
                    panel_order={"chart-1": [CH2, CH1]})
    got = merged(base, ours, theirs)
    assert asked(got) == {'Chart "P"': ["deleted", "kept"]}
    assert got["layout"]["routes"] == {CH1: ["chart-1"], CH2: ["chart-1"]}
    assert got["panel_order"] == {"chart-1": [CH2, CH1]}


def test_a_control_a_group_or_a_camera_somebody_used_is_not_deleted_unasked():
    box, slider, view = panel("group", 1, "Box"), panel("slider", 2, "U"), panel("image", 3, "Cam")
    base = layout(box, slider, view)
    used = layout(box, slider, view, panel("chart", 4, "In", group="group-1"),
                  routes={"ui/slider-2": [SUPPLY + "#voltage"]},
                  detectors=[{"id": "det1", "name": "D", "sink": "image-3", "roi": [1, 2, 3, 4]}])
    got = merged(base, layout(), used)
    assert set(asked(got)) == {'Group box "Box"', 'Slider "U"', 'Camera view "Cam"'}
    assert got["layout"]["routes"] and items(got, "detectors")["det1"]["sink"] in items(got)


def test_a_composition_whose_analysis_was_set_up_is_not_deleted_unasked():
    """The settings are at the analysis; the panel is what a person sees and deletes."""
    comp = panel("composition", 1, "Gases", {"mc": 64})
    routes = {SPECTRUM: ["composition-1", "procin/gas1"]}
    base = layout(comp, processors=[gas(1)], routes=routes)
    got = merged(base, layout(), layout(comp, processors=[gas(1, gases=["H2", "Ar"])],
                                        routes=routes))
    assert 'Gas composition "Gases"' in asked(got)
    assert items(got, "processors")["gas1"]["state"]["gases"] == ["H2", "Ar"]
    # what the app does by itself (instruments of that bench, copies) is no reason to ask
    got = merged(base, layout(), layout(panel("composition", 1, "Gases", {"mc": 64, "gases": [
        "H2"]}), processors=[gas(1)], routes=routes) | {"devices": [{"uuid": RGA}]})
    assert not asked(got) and not got["layout"]["panels"]


# --- arrangement, order of the curves, window ---------------------------------------------------

def shared(at, by_="alpha", tab="chart-1"):
    return {"format": 1, "areas": {"top": {"size": 1.0, "node": {"panel": tab}}}, "groups": {},
            "shared_by": by_, "shared_at": at}


@pytest.mark.parametrize("a, b", [
    (("2026-12-24T10:00:00Z", "alpha"), ("2026-12-24T09:00:00Z", "beta")),
    (("2026-12-24T10:00:00Z", "alpha"), ("2026-12-24T10:00:00Z", "beta")),
    (("2026-12-24T10:00:00Z", "alpha"), ("yesterday", "beta")),
    (("2026-12-24T10:00:00Z", "alpha"), (None, "beta"))])
def test_the_later_share_wins_as_in_the_app(a, b):
    """The same one as ``arrangement.order`` picks on every bench since 1.4.3."""
    x, y = shared(*a), shared(*b, tab="chart-2")
    got = merged(layout(arrangement=shared("2026-12-01T00:00:00Z")), layout(arrangement=x),
                 layout(arrangement=y))
    info = {id(t): {"shared_at": t["shared_at"], "shared_by": t["shared_by"], "tree": t}
            for t in (x, y)}
    assert got["arrangement"] == max((x, y), key=lambda t: arrangement.order(info[id(t)]))
    assert not asked(got)


def test_what_an_old_version_does_not_know_is_not_deleted():
    chart = panel("chart", 1, "P")
    base = layout(chart, panel("chart", 2, "Q"), routes={CH1: ["chart-1"], CH2: ["chart-1"]},
                  panel_order={"chart-1": [CH2, CH1], "chart-2": [CH1, CH2]},
                  arrangement=shared("2026-12-24T10:00:00Z"))
    old = layout({**chart, "title": "Pressure"}, routes=base["layout"]["routes"])
    for version in ("1.4.2", None):
        got = merged(base, old, layout(chart, panel("chart", 2, "Q"), panel("chart", 3, "R"),
                                       routes=base["layout"]["routes"],
                                       panel_order=base["panel_order"],
                                       arrangement=shared("2026-12-24T11:00:00Z")),
                     (by(ANNA, version), BOB))
        assert got["arrangement"]["shared_at"] == "2026-12-24T11:00:00Z"
        assert got["panel_order"] == {"chart-1": [CH2, CH1]}, "chart-2 went, and its order"
        assert list(items(got)) == ["chart-1", "chart-3"] and not asked(got)


def test_the_instruments_of_a_layout_outlast_a_bench_that_has_none_of_them():
    """1.4.2 empties the list when it opens the layout without them. That is the newer
    change here, against somebody whose instrument was only set to another rate."""
    def doc(*devices, **more):
        return {**layout(panel("chart", 1, "P")), "devices": list(devices), **more}
    supply = {"uuid": SUPPLY, "friendly": "Supply", "rate_hz": 1.0}
    faster = {**supply, "rate_hz": 2.0}
    assert merged(doc(supply), doc(faster), doc())["devices"] == [faster]
    assert merged(doc(supply), doc(), doc(faster))["devices"] == [faster]
    slower = {**supply, "rate_hz": 0.5}
    assert merged(doc(supply), doc(faster), doc(slower))["devices"] == [slower], "the newer"
    assert merged(doc(supply), doc(supply, later=1), doc())["devices"] == [supply]


def test_the_window_state_is_that_of_the_arrangement_in_the_file():
    """An old version shows a layout by ``dock`` alone, a new one by the arrangement."""
    base = layout(dock={"workspace": "old"}, arrangement=shared("2026-12-24T09:00:00Z"))
    ours = layout(dock={"workspace": "A"}, arrangement=shared("2026-12-24T10:00:00Z"))
    theirs = layout(panel("chart", 1, "P"), dock={"workspace": "B"},
                    arrangement=base["arrangement"])
    assert merged(base, ours, theirs)["dock"] == {"workspace": "A"}


# --- the other files ------------------------------------------------------------------------------

def test_what_the_app_does_to_the_project_file_is_no_question():
    base = json.loads(file_of("1.4.6", "hub", "project.json"))
    ours = {**base, "version": 5, "modified": "2026-12-24T09:00:00+00:00", "git_remote": "",
            "name": "Kammer 3"}
    theirs = {**base, "version": 7, "modified": "2026-12-24T08:59:00+00:00", "filters": {},
              "description": "New seal"}
    got = merged(base, ours, theirs, relpath="project.json")
    assert (got["version"], got["modified"]) == (7, "2026-12-24T09:00:00+00:00")
    assert got["git_remote"] == base["git_remote"], "1.4.0 empties it by itself"
    assert (got["name"], got["description"], got["filters"]) == ("Kammer 3", "New seal", {})
    assert got["id"] == base["id"] and not asked(got)


def test_a_campaign_is_one_value_and_a_bookmark_is_told_by_its_name():
    base = json.loads(file_of("1.4.6", "rich", "project.json"))
    start = base["span"]["t0"]
    ours = {**base, "span": {"t0": start, "t1": start + 10}, "favorites": {
        "sources": [], "windows": [{"name": "Leak test", "t0": 1.0, "t1": 2.0}]}}
    theirs = {**base, "span": {"t0": start + 99, "t1": None}, "favorites": {
        "sources": [], "windows": [*base["favorites"]["windows"],
                                   {"name": "Night 2", "t0": 5.0, "t1": 6.0}]}}
    got = merged(base, ours, theirs, relpath="project.json")
    assert asked(got) == {"Campaign start and end": [ours["span"], theirs["span"]]}
    assert got["favorites"]["windows"] == [{"name": "Leak test", "t0": 1.0, "t1": 2.0},
                                           {"name": "Night 2", "t0": 5.0, "t1": 6.0}]


def test_names_say_which_channel_as_well_as_the_file_can():
    base, ours, theirs = ({"names": {CH1: n, "gas/gas1/H2": n}} for n in ("Ion", "A", "B"))
    got = merged(base, ours, theirs, relpath="source_names.json")
    assert set(asked(got)) == {'Name of channel "Ion" (ch1 of instrument a0000000)',
                               'Name of channel "Ion" (gas/gas1/H2)'}
    got = merged(None, ours, theirs, relpath="source_names.json")
    assert "Name of channel ch1 of instrument a0000000" in asked(got)
    assert merged(base, None, {"names": {CH1: "Ion"}}, relpath="source_names.json") is None, \
        "no names, no file: so the app deletes it, too"


def test_colours_merge_as_since_1_4_3_and_never_ask():
    base, ours, theirs = ({CH1: a, CH2: b} for a, b in (
        ("#111111", "#222222"), ("#111111", "#333333"), ("#444444", "#222222")))
    got = merged(*({"colors": c} for c in (base, ours, theirs)), relpath="source_colors.json")
    assert got["colors"] == channelcolors.merge3(base, ours, theirs)
    both = merged({"colors": base}, {"colors": {**base, CH1: "#aa0000"}},
                  {"colors": {**base, CH1: "#bb0000"}}, relpath="source_colors.json")
    assert both["colors"][CH1] == "#bb0000" and not asked(both)


def test_an_empty_channel_list_means_all_so_no_merge_makes_one():
    def channels(*keys):
        return {"sources": [{"key": k} for k in keys]}
    base = channels(CH1, CH2)
    got = merged(base, channels(CH1), channels(CH2), relpath="sources.json")
    assert got["sources"] and set(asked(got)) == {"Channels of the project"}
    labelled = {"sources": [{"key": CH1, "label": "x"}, {"key": CH2}]}
    got = merged(labelled, channels(CH2, CH1, CH3), {**labelled, "later": 1},
                 relpath="sources.json")
    assert {c["key"]: c.get("label") for c in got["sources"]} == {CH1: "x", CH2: None, CH3: None}


# --- procedures: a merge starts nothing -----------------------------------------------------------

PROCEDURES = "procedures/instances.json"


def job(n="1", **more):
    return {"id": f"job{n}", "name": f"Job {n}", "template": "ramp", "file": "procedures/ramp.py",
            "params": {"volts": 5.0}, "watch": "campaign", "heading": "", "doc": "",
            "bindings": {"p": CH1}, **more}


def jobs(*those):
    return {"version": 1, "instances": list(those)}


def test_a_script_never_gets_the_settings_of_another():
    base = jobs(job())
    ours = jobs(job(params={"volts": 99.0}, bindings={"p": CH2}))
    theirs = jobs(job(file="procedures/zap.py", template="zap", params={}))
    for sides in ((ANNA, BOB), (BOB, ANNA)):
        got = merged(base, ours, theirs, sides, relpath=PROCEDURES)
        assert got["instances"][0] in (ours["instances"][0], theirs["instances"][0])
        assert list(asked(got)) == ['Procedure "Job 1"']


def test_two_settings_of_a_procedure_are_one_question():
    base = jobs(job(params={"volts": 5.0, "amps": 1.0}))
    got = merged(base, jobs(job(params={"volts": 50.0, "amps": 1.0})),
                 jobs(job(params={"volts": 5.0, "amps": 9.0}, bindings={"p": CH1, "q": CH2})),
                 relpath=PROCEDURES)
    assert got["instances"] == [job(params={"volts": 5.0, "amps": 9.0},
                                    bindings={"p": CH1, "q": CH2})]
    assert asked(got) == {'Procedure "Job 1" > settings': [{"volts": 50.0, "amps": 1.0},
                                                           {"volts": 5.0, "amps": 9.0}]}


def test_a_deleted_procedure_stays_deleted_and_can_be_had_back():
    edited = job(params={"volts": 50.0})
    for sides in ((ANNA, BOB), (BOB, ANNA)):
        got = merged(jobs(job(), job("2")), jobs(job("2")), jobs(edited, job("2")), sides,
                     relpath=PROCEDURES)
        assert got["instances"] == [job("2")]
        (label, values), = asked(got).items()
        assert label == 'Procedure "Job 1"' and edited in values and "deleted" in values


def test_what_has_to_be_switched_off_after_a_sync():
    def off(before, after):
        return to_switch_off(before and bytes_of(before, PROCEDURES),
                             after and bytes_of(after, PROCEDURES))
    assert off(jobs(job()), jobs(job(params={}, name="x", bindings={}))) == []
    assert off(jobs(job()), jobs(job(file="procedures/zap.py"))) == ["job1"]
    assert off(jobs(job("2")), jobs(job(), job("2"))) == ["job1"], "it came back"
    assert off(None, jobs(job())) == ["job1"] and off(jobs(job()), None) == []
    assert off(jobs(job()), jobs(job(), job(file="b.py"))) == ["job1"], "one id twice"
    bare = json.dumps([job(id=7), "x", {"id": ""}]).encode()    # the app reads this, too
    assert to_switch_off(None, bare) == ["7"]
    assert to_switch_off(b"{broken", bare) == ["7"] and to_switch_off(bare, b"\xff{") == []


def test_no_merge_of_random_edits_makes_up_a_procedure():
    """Which script, with which numbers: always as one side has it. And whatever is in
    the list without having been in ``ours`` like that is in ``to_switch_off``."""
    rng = random.Random(3)
    script = [("procedures/a.py", "a"), ("procedures/b.py", "b"), ("", "a")]

    def edit(entries):
        out = [dict(e) for e in entries if rng.random() > .2]
        for e in out:
            if rng.random() < .3:
                e["file"], e["template"] = rng.choice(script)
            if rng.random() < .3:
                e["params"] = {"volts": rng.random()}
            if rng.random() < .3:
                e["name"] = f"N{rng.random()}"
        return out + [job(str(rng.randint(5, 6)))] * (rng.random() < .3)

    def what(e):
        return e["id"], e["file"], e["template"], json.dumps(e["params"])
    for _ in range(300):
        base = [job(str(n)) for n in range(1, 4)]
        ours, theirs = edit(base), edit(base)
        raw = [bytes_of(jobs(*e), PROCEDURES) for e in (base, ours, theirs)]
        got = merge_file(PROCEDURES, *raw, (ANNA, BOB))
        now = json.loads(got.data)["instances"] if got.data else []
        assert {what(e) for e in now} <= {what(e) for e in (*ours, *theirs)}
        assert len({e["id"] for e in now}) == len(now)
        was = {what(e)[:3] for e in ours}
        assert {e["id"] for e in now if what(e)[:3] not in was} == \
            set(to_switch_off(raw[1], got.data))


# --- the schemas fit the app -------------------------------------------------------------------------

def known(node):
    return {k: f for k, f in node.fields.items() if k != REST}


def test_the_panels_of_the_app_are_the_panels_of_the_schema(qapp):
    from ferrodac.ui.panels import PANEL_TYPES
    from ferrodac.ui.workspace import GroupPanel
    names = {kind: name for kind, (name, _) in PANEL_TYPES.items()}
    assert {**names, "group": schema_layout.WORDS["group"]} == schema_layout.WORDS
    assert GroupPanel.kind == "group"
    for kind, (_, cls) in PANEL_TYPES.items():
        widget = cls()
        state = widget.state()
        widget.deleteLater()
        node = schema_layout.PANELS.item
        node = node.kinds.get(kind, node.other).fields["state"]
        if not isinstance(node, Record):
            if kind != "composition":
                assert state == {}, f"{kind} has settings now: give it a node in PANELS"
            continue
        fields = known(node)
        assert state.keys() <= fields.keys(), f"{kind}: {state.keys() - fields.keys()} is new"
        for key, value in state.items():
            if isinstance(fields[key], Value) and fields[key].default is not MISSING:
                assert fields[key].default == value, f"{kind}/{key}: another default"


def test_a_new_gas_analysis_is_the_one_the_schema_knows(qapp):
    """``_NEW_GAS_ANALYSIS`` in schema_layout.py: with other settings somebody set it up."""
    from ferrodac.analysis import PROCESSOR_TYPES
    from ferrodac.ui.panels import CompositionPanel
    comp = CompositionPanel()
    state = PROCESSOR_TYPES["gas"]("gas1", SPECTRUM, **comp.state()).state()
    comp.deleteLater()
    assert state == gas(1)["state"]
    assert state == schema_layout._NEW_GAS_ANALYSIS
    known_kinds = schema_layout.PROCESSORS.item.kinds
    assert set(PROCESSOR_TYPES) == set(known_kinds), "another kind: give it a node"
    fields = known(known_kinds["cursor"].fields["state"])
    state = PROCESSOR_TYPES["cursor"]("cur1", SPECTRUM, mz=18.0).state()
    assert state.keys() == fields.keys()
    assert all(f.default == state[k] for k, f in fields.items() if f.default is not MISSING)


def test_a_text_detection_has_the_settings_of_the_schema():
    from ferrodac.vision.detector import CONFIG_FIELDS, Detector
    fields = known(schema_layout.READER)
    assert list(fields)[4:] == list(CONFIG_FIELDS)
    new = Detector("det1", "D", "image-1", (1, 2, 3, 4))
    for key in CONFIG_FIELDS:
        assert getattr(new, key) == fields[key].default, key


def test_every_rule_that_never_asks_says_why():
    def silent(node, path=""):
        if isinstance(node, Silent):
            yield path, node
        for attr in ("fields", "kinds"):
            for k, child in getattr(node, attr, {}).items():
                yield from silent(child, f"{path}/{k}")
        for attr in ("item", "other"):
            if getattr(node, attr, None) is not None:
                yield from silent(getattr(node, attr), path)
    from ferrodac.core.sharedstate.table import TABLE
    found = [(glob, path, node) for glob, kind in TABLE if kind.schema
             for path, node in silent(kind.schema)]
    assert len(found) > 15
    for glob, path, node in found:
        assert len(node.why) > 15, (glob, path)


# --- odd content, and time --------------------------------------------------------------------------

ODD = [None, 0, -1.5, True, "", "x", [], {}, [None], {"id": None}, float("nan"), {"x": [{}]},
       "chart-1", ["chart-1", 3], [["a"]], 10 ** 30]


def bend(value, rng, p):
    """The document with some of its parts replaced by something odd."""
    if rng.random() < p:
        return rng.choice(ODD)
    if isinstance(value, dict):
        return {k: bend(v, rng, p) for k, v in value.items() if rng.random() > p}
    if isinstance(value, list):
        return [bend(v, rng, p) for v in value for _ in range(1 + (rng.random() < p))]
    return value


@pytest.mark.parametrize("name", ["layout", "project.json", "sources.json", "source_names.json",
                                  "source_colors.json", PROCEDURES])
def test_odd_content_never_fails(name):
    rng = random.Random(name)
    if name == "layout":
        path = "layouts/Main.json"
        base = layout(panel("chart", 1, "P", {"logy": True}), panel("gauge", 2, "G", {"max": 1.0}),
                      panel("group", 3, "B", {"dock": "AAAA"}), panel("slider", 4, "S", {"pos": 1}),
                      panel("image", 5, "C", group="group-3"), panel("composition", 6, "K"),
                      processors=[cursor(1, 18.0, "W"), gas(1)],
                      detectors=[{"id": "det1", "name": "D", "sink": "image-5", "roi": [1, 2]}],
                      routes={CH1: ["chart-1", "gauge-2"], SPECTRUM: ["procin/cur1"],
                              "ui/slider-4": [SUPPLY + "#u"], "cv/det1": ["chart-1"]},
                      panel_order={"chart-1": [CH1, "cv/det1"]},
                      arrangement=shared("2026-12-24T10:00:00Z"))
    else:
        path, base = name, json.loads(file_of("1.4.6", "rich", name))
    for n in range(150):
        docs = [bend(base, rng, p) for p in ((0, .05, .05) if n % 2 else (.03, .03, .1))]
        raw = [json.dumps(d if isinstance(d, dict) else {}).encode() for d in docs]
        got = merge_file(path, *raw, (ANNA, BOB))
        assert got.data == merge_file(path, raw[0], raw[2], raw[1], (BOB, ANNA)).data
        if got.data is not None:
            again = merge_file(path, got.data, got.data, got.data, (ANNA, BOB))
            assert again.data == got.data
            # (one of two entries with one id was deleted: the other reads as its return)
            twin = [c for c in got.conflicts if path == PROCEDURES and "in_force" not in c
                    and c["field"][len("instances["):-1].encode() in got.data.split(
                        b'\n "instances": ')[-1]]
            assert twin or again.conflicts == got.conflicts
            whole = {"layouts/Main.json": bytes_of(layout(detectors=[{"id": "det1"}])),
                     path: got.data}
            names = {"reader": {"det1": "detu0123456789"}, "panel": {"slider-11": "slider-u1"}}
            for new in follow_ids(whole, {"layouts/Main.json": names}).values():
                assert json.loads(new)


def test_a_big_layout_is_merged_quickly():
    """The sync waits for it, and a bench may have a dozen: well under 100 ms each on the
    dev box, 200 KB; the limit here leaves room for a loaded one."""
    def big(n, anna="", bob=""):
        charts = [panel("chart", i, f"Chart {i}{anna if i % 9 == 0 else bob if i % 9 == 4 else ''}",
                        {"ylabel": "p", "show_sigma": False, "sigma_k": 1.0, "logy": True})
                  for i in range(n)]
        return layout(*charts, *(panel("gauge", f"{anna}{i}", "G") for i in range(4) if anna),
                      processors=[cursor(i, float(i), f"m{i}") for i in range(n // 4)],
                      routes={f"{GAUGE}/ch{i}": [f"chart-{i}", f"chart-{(i * 7) % n}"]
                              for i in range(n)},
                      panel_order={f"chart-{i}": [f"{GAUGE}/ch{i}", f"{GAUGE}/ch{i + 1}"]
                                   for i in range(n)})
    raw = [bytes_of(d) for d in (big(420), big(420, anna=" A"), big(420, bob=" B"))]
    assert len(raw[0]) > 200_000
    best = 9.0
    for _ in range(3):
        start = time.perf_counter()
        got = merge_file("layouts/Big.json", *raw, (ANNA, BOB))
        best = min(best, time.perf_counter() - start)
    assert not got.conflicts and best < 1.0, best


def test_the_labels_of_the_other_files_stand_for_themselves():
    """The list of questions of a project has them from several files."""
    for node in (schema_project.PROJECT.fields["name"], schema_project.PROJECT.fields["span"]):
        assert node.label.split()[0] in ("Project", "Campaign")
