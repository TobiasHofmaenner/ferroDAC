"""A hub record merged into a project's files, with the schemas of the files (FE-4 will
do it; nothing in the app does yet).

A record is another form of ``project.json``, ``sources.json`` and the layouts, with less
in it (``Project.to_record``). ``record_documents`` turns it into those files, and there
"empty" has to be written out: on the wire an empty text or list is left out. So for a
field that every version sends, missing means empty. For the others it means that the
record says nothing, and so they are left out here, too.

The merge then is the usual one: the base is the last record that was applied, one side
the record that arrives, the other the files of this bench.
"""

from __future__ import annotations

import json

import pytest
from sharedstate_files import ANNA, asked, bytes_of, file_of, layout, merged, panel

from ferrodac.core.sharedstate import Side, merge_file

HUB = Side(1_765_900_000, "7", "Bob", "Apparatnix", None, record=True)


def record_documents(rec: dict) -> dict:
    """The files a record speaks of: {relpath: document, or for a layout its text}."""
    project = {k: rec[k] for k in ("id", "name", "created", "version", "git_remote")
               if rec.get(k)}
    project["description"] = rec.get("description", "")
    project["favorites"] = {"windows": [
        {"name": w.get("name", ""), "t0": w.get("t0", 0.0), "t1": w.get("t1", 0.0)}
        for w in rec.get("windows") or ()]}
    if rec.get("span_t0"):              # without an end: the campaign is open
        project["span"] = {"t0": rec["span_t0"], "t1": rec.get("span_t1") or None}
    return {"project.json": project,
            # Their order in a record is random; sorted, no record reorders the file's.
            "sources.json": {"sources": [{"key": k} for k in sorted(rec.get("sources") or ())]},
            **{f"layouts/{name}.json": text for name, text in (rec.get("layouts") or {}).items()}}


def record(**more):
    raw = file_of("1.4.6", "hub", "record.json")
    return {k: v for k, v in {**json.loads(raw), **more}.items() if v not in (None, "", [], 0.0)}


def files(**more):
    """This bench's files after that record was applied, and used since."""
    project = json.loads(file_of("1.4.6", "hub", "project.json"))
    return {**project, "filters": {"a": 1}, "later": "x", **more}


def arrives(now, rec, name="project.json", was=None):
    """``now``: this bench's document; ``rec`` arrives, after ``was`` was applied."""
    base, theirs = (record_documents(r)[name] for r in (was or record(), rec))
    return merged(base, now, theirs, (ANNA, HUB), name)


def test_a_record_that_says_nothing_new_changes_nothing():
    now = files()
    assert arrives(now, record()) == now
    # nor does one that only counts on: 1.4.0 publishes at every reconnect
    got = arrives(now, record(version=9, modified="2026-12-25T00:00:00+00:00"))
    assert got == {**now, "version": 9}


def test_what_a_record_cannot_say_stays():
    now = files(modified="2026-12-24T12:00:00+00:00")
    got = arrives(now, record(name="Kammer 3", git_remote=None, created=None, span_t0=None,
                              span_t1=None, version=9))
    assert got == {**now, "name": "Kammer 3", "version": 9}
    assert got["filters"] == {"a": 1} and got["later"] == "x" and got["span"]


def test_what_a_record_leaves_out_because_it_is_empty_is_cleared():
    with_text = record()
    assert with_text["description"] and with_text["windows"] and with_text["sources"]
    cleared = json.loads(file_of("1.4.6", "hub", "record_cleared.json"))
    got = arrives(files(), cleared)
    assert got["description"] == "" and got["favorites"]["windows"] == []
    channels = record_documents(with_text)["sources.json"]
    assert arrives(channels, cleared, "sources.json") == {"sources": []}, "all channels"


def test_an_edit_here_and_a_record_are_both_taken():
    """Up to 1.4.6 the record won, and took the edit away."""
    windows = [{"name": "Night 2", "t0": 5.0, "t1": 6.0}]
    now = files(description="Leak at the flange", span={"t0": 1764570000.25, "t1": 1764800000.0})
    got = arrives(now, record(name="Kammer 3", windows=record()["windows"] + windows))
    assert (got["name"], got["description"]) == ("Kammer 3", "Leak at the flange")
    assert got["favorites"]["windows"][-1] == windows[0]
    assert got["span"] == now["span"] and not asked(got)
    got = arrives(files(name="Kammer A"), record(name="Kammer B"))
    assert asked(got) == {"Project name": ["Kammer A", "Kammer B"]}


def test_the_channels_of_a_record_come_in_any_order_and_without_what_the_file_adds():
    now = {"sources": [{"key": k, "label": k[-3:]} for k in record()["sources"]], "later": 1}
    keys = record()["sources"]
    assert arrives(now, record(sources=keys[::-1]), "sources.json") == now
    got = arrives(now, record(sources=[*keys[1:], "x/new"]), "sources.json")
    assert {c["key"]: c.get("label") for c in got["sources"]} == {
        **{k: k[-3:] for k in keys[1:]}, "x/new": None}


def test_a_layout_in_a_record_is_the_file_itself():
    """Questions included: it is the one part of a record that can carry them."""
    base = layout(panel("chart", 1, "P"))
    now = layout(panel("chart", 1, "Pressure"))
    text = bytes_of(layout(panel("chart", 1, "Chamber"))).decode()
    rec = record_documents(record(layouts={"Main": text}))
    assert rec["layouts/Main.json"] == text
    path = "layouts/Main.json"
    got = merge_file(path, bytes_of(base), bytes_of(now), text.encode(), (ANNA, HUB))
    asks = {'Chart "P" > title': ["Pressure", "Chamber"]}
    assert asked(json.loads(got.data)) == asks
    # published, and taken in by a bench that edited something else
    other = layout(panel("chart", 1, "Chamber"), panel("gauge", 2, "G"))
    got = merge_file(path, text.encode(), bytes_of(other), got.data, (ANNA, HUB))
    assert asked(json.loads(got.data)) == asks
    assert len(json.loads(got.data)["layout"]["panels"]) == 2


@pytest.mark.parametrize("name", ["source_names.json", "source_colors.json",
                                  "procedures/instances.json"])
def test_the_other_files_are_not_in_a_record(name):
    assert name not in record_documents(record())
