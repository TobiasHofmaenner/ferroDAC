"""Merges of files that the released versions wrote (``tests/data/sharedstate``).

``layouts/``: a layout with every kind of panel, made with 1.4.0 and with 1.4.6
(``<maker>-base``); Anna and Bob each edited it with every version from 1.4.0 to 1.4.6,
and every version only opened it (tests/harness/sharedstate_fixtures.py, which made
them, says what they did). ``files/``: the other files of a project, in the stages
``rich``, ``edited``, ``resaved`` (saved again without an edit), ``cleared``, ``hub``
and ``hub_edited`` (as the hub gave them to another bench), ``marks_edited`` (a file
with a question in it, edited). All versions write those alike but for ids and times,
so only 1.4.0's and 1.4.6's are here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import os
import random

import pytest
from sharedstate_files import (
    ANNA,
    BOB,
    DATA,
    LAYOUTS,
    asked,
    bytes_of,
    file_of,
    items,
    merged,
)

from ferrodac.core.sharedstate import classify, dump, merge_file, schema_layout
from ferrodac.core.sharedstate.types import ByKind, Keyed, Map, Record, Set, Silent, pick
from tests.harness.fleet import RELEASES
from tests.harness.sharedstate_fixtures import content, written_by

VERSIONS = list(RELEASES)
#: that made the layout
MAKERS = ("1.4.0", "1.4.6")
PATH = "layouts/Rich.json"


def by(side, version):
    """1.4.0 leaves no trace of its version in a commit."""
    return dataclasses.replace(side, version=None if version == "1.4.0" else version)


def layout_of(maker, what="base", version="1.4.6"):
    return written_by(LAYOUTS, maker, what, version)


def merge(maker, ours, theirs):
    """``ours`` and ``theirs``: (what, version), Anna's side and Bob's."""
    return merged(layout_of(maker), layout_of(maker, *ours), layout_of(maker, *theirs),
                  (by(ANNA, ours[1]), by(BOB, theirs[1])), PATH)


def said(doc):
    """What a layout says, without what the versions differ in by themselves: the
    instruments and the window of the bench, the order of things, the marks, and what
    1.4.0 to 1.4.2 drop."""
    doc = content(json.dumps(doc).encode())
    for key in ("devices", "panel_order", "arrangement", "_conflicts"):
        doc.pop(key, None)
    inner = doc["layout"]
    for what in ("panels", "processors", "detectors"):
        inner[what] = {i["id"]: i for i in inner[what]}
    return doc


PAIRS = [(m, a, b) for m in MAKERS for a, b in itertools.product(VERSIONS, VERSIONS)]


def test_two_edits_of_any_two_versions_merge_to_the_same():
    results = {m: merge(m, ("anna", "1.4.6"), ("bob", "1.4.6")) for m in MAKERS}
    for maker, a, b in PAIRS:
        got = merge(maker, ("anna", a), ("bob", b))
        assert said(got) == said(results[maker]), (maker, a, b)
        assert got["_conflicts"] == results[maker]["_conflicts"], (maker, a, b)
        assert got.get("arrangement") == json.loads(layout_of(maker)).get("arrangement")
        if maker == "1.4.6":
            assert set(got["panel_order"]) >= {"chart-1", "numeric-6", "bars-7"}


def test_what_the_merge_makes_of_annas_and_bobs_edits():
    base = json.loads(layout_of("1.4.6"))
    got = merge("1.4.6", ("anna", "1.4.2"), ("bob", "1.4.6"))
    volts = {"min": 0.0, "max": 60.0, "step": 0.5, "unit": "V"}
    assert asked(got) == {
        'Bars "Gas bars"': ["deleted", "kept"],
        'Camera view "Camera" > title': ["Camera 1", "Flange camera"],
        'Slider "Voltage setpoint" > range, step and unit': [volts, {**volts, "max": 24.0}]}

    panels, routes = items(got), got["layout"]["routes"]
    was, was_routed = items(base), base["layout"]["routes"]
    gauge, rga = (f"a000000000004000800000000000000{n}" for n in (1, 2))
    # one panel, a setting each
    assert panels["chart-1"]["title"] == "Pressures"
    assert panels["chart-1"]["state"] == {"ylabel": "p / mbar", "show_sigma": True,
                                          "sigma_k": 2.0, "logy": False}
    assert panels["gauge-8"]["title"] == "Chamber \u00b5bar"
    assert panels["gauge-8"]["state"] == {**was["gauge-8"]["state"], "max": 500.0,
                                          "zones": "0..100:green, 100..500:red"}
    # one input, Anna's new channel, and Bob's in a chart
    assert "gauge-8" in routes[gauge + "/ch2"] and "gauge-8" not in routes[gauge + "/ch1"]
    assert "chart-1" in routes[gauge + "/ch3"]
    # deleted by one; and by one who did not see the other's edit
    assert "doc-14" not in panels and "button-12" not in panels
    assert not any(k == "ui/button-12" for k in routes)
    assert panels["bars-7"]["title"] == "Residual gas"
    assert [k for k, v in routes.items() if "bars-7" in v] == \
        [k for k, v in was_routed.items() if "bars-7" in v], "with its bars"
    # both added a chart-17 and a cur2
    titles = {p["title"]: p["id"] for p in panels.values()}
    cursors = {p["state"]["name"]: p for p in got["layout"]["processors"] if p["kind"] == "cursor"}
    assert titles["Nitrogen"] == "chart-17" and cursors["N2"]["id"] == "cur2"
    assert titles["Carbon dioxide"].startswith("chart-u")
    assert cursors["CO2"]["id"].startswith("curu")
    assert routes["cur/cur2"] == ["chart-17", "numeric-6"]
    assert routes["cur/" + cursors["CO2"]["id"]] == [titles["Carbon dioxide"]]
    assert set(routes[rga + "/spectrum"]) - set(was_routed[rga + "/spectrum"]) == {
        "procin/" + cursors[n]["id"] for n in ("N2", "CO2")}
    assert panels["numeric-19"]["group"] == "group-18" == titles["Foreline"]
    # and what nobody else touched
    assert items(got, "processors")["gas1"]["state"]["sparsity"] == 0.5
    assert panels["waterfall-4"]["state"]["rows"] == 800
    untouched = ("group-2", "spectrum-3", "specwf-5", "toggle-13", "imagetile-15", "chart-16")
    assert [panels[i].get("title") for i in untouched] == [was[i]["title"] for i in untouched]
    assert got["layout"]["detectors"] == base["layout"]["detectors"]
    assert got["layout"]["export_default"] == base["layout"]["export_default"]
    assert got["layout"]["default_sink"] == "chart-1"


def test_who_only_opens_a_layout_has_no_say_and_drops_nothing():
    """1.4.0 to 1.4.2 write it again when they open it, without the arrangement, the
    order of the curves, and the instruments that are not there."""
    for maker, a, b in PAIRS:
        base = json.loads(layout_of(maker))
        gone = merged(layout_of(maker), None, layout_of(maker, "opened", b),
                      (ANNA, by(BOB, b)), PATH)
        assert gone is None, "nor against somebody who deleted it"
        both = merge(maker, ("opened", a), ("opened", b))
        assert not asked(both) and said(both) == said(base), (maker, a, b)
        for who in ("anna", "bob"):
            edit = json.loads(layout_of(maker, who, a))
            got = merge(maker, (who, a), ("opened", b))
            assert not asked(got) and said(got) == said(edit), (maker, who, a, b)
            assert "doc-14" not in items(got) or who == "bob", "a deletion stands against it"
            assert bool(got["devices"]) >= bool(edit["devices"]), "the instruments stay listed"
            # (Where the other side did not touch the file, it is as the one side wrote it:
            # an old version's edit then has no arrangement. The app deals with that, 8.5.)
            for key in ("arrangement", "panel_order"):
                assert (key in base) <= (key in got) or layout_of(maker, "opened", b) == \
                    layout_of(maker), (maker, who, a, b, key)
            assert not got.get("panel_order", {}).keys() - items(got).keys()


#: The merged bytes. Benches merge for themselves, and rely on every other one getting
#: the same. That holds between benches that merge alike. When these change, two versions
#: that are both in use make different files of the same two: that costs another merge,
#: and can ask about something nobody did. So a change here needs a reason, a line in
#: DESIGN 8.6, and a thought for the versions that are out.
DIGESTS = os.path.join(DATA, "digests.json")


def digests() -> dict:
    got = {}
    for maker in MAKERS:
        for (a, x), (b, y) in itertools.product(itertools.product(
                ("anna", "opened"), ("1.4.0", "1.4.3")), itertools.product(
                ("bob", "opened"), ("1.4.0", "1.4.3"))):
            data = merge_file(PATH, layout_of(maker), layout_of(maker, a, x),
                              layout_of(maker, b, y), (by(ANNA, x), by(BOB, y))).data
            got[f"{maker} {a}-{x} {b}-{y}"] = hashlib.sha256(data).hexdigest()[:16]
    for name in FILES:
        for a, b in (("edited", "hub_edited"), ("edited", "cleared"), ("cleared", "hub_edited")):
            data = merge_file(name, *(file_of("1.4.6", s, name) for s in ("rich", a, b)),
                              (ANNA, BOB)).data
            got[f"{name} {a} {b}"] = hashlib.sha256(data or b"").hexdigest()[:16]
    return got


def test_the_merged_bytes_stay_what_they_are():
    got = digests()
    with open(DIGESTS, encoding="utf-8") as fh:
        want = json.load(fh)
    changed = {k: v for k, v in got.items() if want.get(k) != v}
    assert got == want, "changed: " + json.dumps(changed, indent=1)


def test_the_merged_file_looks_like_one_of_the_app():
    """So the next save of any version changes little. Only where the app itself has no
    fixed order (the options of an instrument, the settings of a gas analysis, which it
    writes as it read them) has the merge one of its own."""
    def fixed(raw):
        doc = json.loads(raw)
        settings = [i["state"] for i in (*doc["layout"]["panels"], *doc["layout"]["processors"])
                    if i["kind"] in ("composition", "gas")]
        for any_order in (*doc["devices"], *settings):
            any_order.clear()
        return json.dumps(doc, indent=2).encode()
    for maker, v in itertools.product(MAKERS, VERSIONS):
        for what in ("anna", "bob", "opened"):
            raw = layout_of(maker, what, v)
            again = dump(classify(PATH), json.loads(raw))
            assert json.loads(again) == json.loads(raw) and fixed(again) == fixed(raw)


# --- nothing is lost ---------------------------------------------------------------------

def leaves(node, value):
    """Every (object, key) a person may have set, and whether the schema calls it silent."""
    node = pick(node, value)
    if isinstance(node, Record):
        parts = [(k, node.node_of(k)) for k in value if k not in ("id", "kind")]
    elif isinstance(node, (Map, Keyed)):
        parts = [(k, node.item) for k in (value if isinstance(node, Map) else range(len(value)))]
    else:
        return
    for key, child in parts:
        if isinstance(child, (Record, Map, Keyed, ByKind)):
            yield from leaves(child, value[key])
        elif not isinstance(child, (Silent, Set)):
            yield value, key


def test_every_edit_of_a_layout_is_in_the_result_or_in_a_question():
    rng = random.Random(11)
    raw = layout_of("1.4.6")
    for n in range(60):
        docs, tokens = [json.loads(raw), json.loads(raw)], []
        for side, doc in zip("AB", docs, strict=True):
            for obj, key in rng.sample(list(leaves(schema_layout.LAYOUT, doc)), 12):
                tokens.append(f"{side}{n}.{len(tokens)}.")
                obj[key] = tokens[-1]
            gone = {p["id"] for p in rng.sample(doc["layout"]["panels"], n % 3)}
            inner = doc["layout"]
            lost = json.dumps([p for p in inner["panels"] if p["id"] in gone])
            tokens = [t for t in tokens if t not in lost]
            inner["panels"] = [p for p in inner["panels"] if p["id"] not in gone]
            for sinks in inner["routes"].values():
                sinks[:] = [s for s in sinks if s not in gone]
        got = merge_file(PATH, raw, *map(bytes_of, docs), (ANNA, BOB))
        assert got.data == merge_file(PATH, raw, *map(bytes_of, docs[::-1]), (BOB, ANNA)).data
        text = got.data.decode()
        assert [t for t in tokens if t not in text] == []


# --- the other files ------------------------------------------------------------------------

FILES = ("project.json", "sources.json", "source_names.json", "source_colors.json",
         "procedures/instances.json")


@pytest.mark.parametrize("version", ["1.4.0", "1.4.6"])
def test_a_save_without_an_edit_asks_nothing(version):
    """``resaved`` is ``edited`` saved again; and ``hub`` is what another bench made of
    the project it got from the hub: a list of its own, other times, less in it."""
    for name in FILES:
        was, now, hub = (file_of(version, s, name) for s in ("edited", "resaved", "hub"))
        if now is None:
            continue
        got = merged(file_of(version, "rich", name), was, now, relpath=name)
        assert got == json.loads(max(was, now)) and not asked(got), name
        if hub is not None and version != "1.4.6":
            got = merged(was, now, hub, relpath=name)
            assert not asked(got), name


@pytest.mark.parametrize("version", ["1.4.0", "1.4.6"])
def test_the_edits_of_two_benches_in_the_other_files(version):
    got = {}
    for name in FILES:
        base = file_of(version, "rich", name)
        got[name] = merged(base, file_of(version, "edited", name),
                           file_of(version, "cleared", name), relpath=name)
    project = got["project.json"]
    assert project["name"] == "Vakuumtest Kammer 2" and project["description"] == ""
    # Anna renamed one bookmark and moved another, Bob deleted all: what she did stays
    assert [w["name"] for w in project["favorites"]["windows"]] == ["Night", "Leak test"]
    assert asked(project) == {'Bookmark "Leak test"': ["kept", "deleted"]}
    if version == "1.4.6":
        assert list(asked(got["source_names.json"])) == [
            'Name of channel "Vorvakuum" (ch1 of instrument a0000000)']
        assert not asked(got["source_colors.json"])
    procedures = got["procedures/instances.json"]
    assert 'Procedure "Pump-down (coarse)"' in asked(procedures)
    assert [e["name"] for e in procedures["instances"]] == ["Pump-down time"]


def test_a_version_that_carries_a_question_along_has_answered_it_by_editing():
    """1.4.x keeps ``_conflicts`` in project.json, also when it edits that very field."""
    raw = file_of("1.4.6", "marks_edited", "project.json")
    was = json.loads(raw)
    question = {"field": "name", "label": "Project name", "in_force": was["name"], "values": [
        {"value": "Other", "by": "Anna", "bench": "a", "at": "2026-12-24T08:00:00Z", "commit": "1"},
        {"value": was["name"], "by": "Bob", "bench": "b", "at": "2026-12-24T09:00:00Z",
         "commit": "2"}]}
    base = {**was, "_conflicts": [question]}
    edit = {**base, "name": "Third name", "modified": "2026-12-25"}
    other = {**base, "description": "x"}
    assert asked(merged(base, {**base, "span": None}, other, relpath="project.json")) == {
        "Project name": ["Other", was["name"]]}
    got = merged(base, edit, other, relpath="project.json")
    assert got["name"] == "Third name" and not asked(got)


def test_no_file_of_the_releases_is_written_differently():
    """Only the order of the keys may differ, where the versions have two themselves."""
    for version in ("1.4.0", "1.4.6"):
        for stage in ("rich", "edited", "cleared", "hub", "hub_edited"):
            for name in FILES:
                raw = file_of(version, stage, name)
                if raw is None:
                    continue
                again = dump(classify(name), json.loads(raw))
                if name == "project.json" and not stage.startswith("hub"):
                    assert json.loads(again) == json.loads(raw)
                else:
                    assert again == raw, (version, stage, name)
