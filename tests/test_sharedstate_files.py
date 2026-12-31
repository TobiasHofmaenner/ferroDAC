"""``core/sharedstate`` on bytes: which file is what, files that are missing or broken,
the bytes that are written, and the rules that span several files."""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest
from sharedstate_screen import (
    ANNA,
    BOB,
    KIND,
    asked,
    chart,
    copy_of,
    gauge,
    merged,
    screen,
    titles,
)

from ferrodac.core import sharedstate
from ferrodac.core.sharedstate import (
    BYTES,
    CODE,
    DOCUMENT,
    TYPED,
    Kind,
    Place,
    Rule,
    Side,
    check,
    classify,
    dump,
    merge_file,
)
from ferrodac.core.sharedstate.files import completed
from ferrodac.core.sharedstate.types import Map, Record, Value

NAMES = Kind(TYPED, Record({"names": Map(Value("Name of"))}), "Channel names",
             sort_keys=True, final_newline=True, empty={"names": {}})
LABELLED = Kind(TYPED, Record({"id": Value(), "label": Value("label")}), "Campaign")
TABLE = [
    ("screens/*.json", KIND),
    ("names.json", NAMES),
    ("campaigns/*/campaign.json", LABELLED),
    ("scripts/**/*.py", Kind(CODE)),
    ("**/*.md", Kind(DOCUMENT)),
]


def file(doc, **how):
    return json.dumps(doc, indent=2, **how).encode()


def merge(base, ours, theirs, path="screens/main.json"):
    got = merge_file(path, base, ours, theirs, (ANNA, BOB), TABLE)
    swapped = merge_file(path, base, theirs, ours, (BOB, ANNA), TABLE)
    assert (got.merged, got.data, got.conflicts) == (
        swapped.merged, swapped.data, swapped.conflicts), "depends on which side is ours"
    return got


# --- which file is what ------------------------------------------------------------------

@pytest.mark.parametrize(("path", "name"), [
    ("screens/main.json", TYPED),
    ("screens/old/main.json", BYTES),
    ("screens/main.json.bak", BYTES),
    ("screens/a\nb.json", TYPED),
    ("other/screens/main.json", BYTES),
    ("campaigns/2026/campaign.json", TYPED),
    ("campaigns/campaign.json", BYTES),
    ("scripts/a.py", CODE),
    ("scripts/deep/er/a.py", CODE),
    ("README.md", DOCUMENT),
    ("docs/x/y.md", DOCUMENT),
    ("photo.png", BYTES),
    ("", BYTES),
])
def test_the_first_pattern_that_matches_says_what_a_file_is(path, name):
    assert classify(path, TABLE).name == name


def test_a_file_without_a_schema_is_left_to_the_caller():
    got = merge_file("README.md", b"a", b"b", b"c", (ANNA, BOB), TABLE)
    assert not got.merged and got.kind.name == DOCUMENT and got.data is None
    assert not merge_file("x.bin", None, b"b", b"c", (ANNA, BOB), TABLE).merged


def test_the_package_needs_neither_qt_nor_the_rest_of_the_app():
    code = ("import sys, ferrodac.core.sharedstate as s; s.classify('x.json');"
            "print([m for m in sys.modules if m.startswith(('PySide6', 'ferrodac.'))"
            " and not m.startswith('ferrodac.core.sharedstate')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout.replace("'", '"')) in ([], ["ferrodac.core"]), out.stdout


# --- files that are missing ------------------------------------------------------------------

def test_a_file_only_one_side_changed_comes_back_to_the_byte():
    base = file(screen(chart(1, "P")))
    odd = b'\xef\xbb\xbf{"panels":[],  "x": 1e3,\r\n "names": {"b": "\xc3\xa4", "a": ""}}\n\n'
    assert merge(base, odd, base).data == odd
    assert merge(None, odd, None).data == odd
    assert merge(base, odd, odd).data == odd
    assert merge(base, None, base).data is None
    assert merge(base, None, None).data is None and merge(base, None, None).merged


def test_a_side_that_only_laid_the_file_out_anew_did_not_change_it():
    base = file(screen(chart(1, "P"), names={"a": "1", "b": "2"}))
    laid_out = json.dumps(json.loads(base), sort_keys=True).encode()
    theirs = file(screen(chart(1, "Water"), names={"a": "1", "b": "2"})) + b"\n"
    assert merge(base, laid_out, theirs).data == theirs


def test_deleted_here_and_edited_there():
    base = file(screen(chart(1, "P"), modified="1"))
    got = merge(base, None, file(screen(chart(1, "Water"), modified="2")))
    entry, = got.conflicts
    assert entry["label"] == 'Screen "main"' and entry["field"] == ""
    assert "in_force" not in entry, "that would be the file in the file"
    assert [sorted(v)[-1] for v in entry["values"]] == ["deleted", "kept"]
    assert titles(json.loads(got.data)) == ["Water"]
    assert merge(base, None, file(screen(chart(1, "P"), modified="2"))).data is None


def test_added_on_both_sides():
    got = merge(None, file(screen(chart(1, "P"), names={"a": "1"})),
                file(screen(chart(1, "P"), gauge(2, "G"), names={"b": "2"})))
    doc = json.loads(got.data)
    assert titles(doc) == ["P", "G"] and doc["names"] == {"a": "1", "b": "2"}


def test_a_file_that_is_deleted_with_its_last_entry():
    """No file and an empty one are the same there, so nobody is asked about the file."""
    def names(**entries):
        return dump(NAMES, {"names": entries}) if entries else None

    def got(*versions):
        return merge(*versions, path="names.json")
    assert got(names(a="1", b="2"), None, names(a="1", b="2", c="3")).data == names(c="3")
    assert got(None, names(a="1"), names(b="2")).data == names(a="1", b="2")
    both = got(names(a="1", b="2"), names(a="1"), names(b="2"))
    assert both.merged and both.data is None and not both.conflicts
    edited = got(names(a="1"), None, names(a="2"))
    assert list(asked(json.loads(edited.data)).values()) == [["deleted", "2"]]


# --- files that are broken -----------------------------------------------------------------------

GOOD = file(screen(chart(1, "P")))
NEWER = file(screen(chart(1, "Water")))
BROKEN = {
    "cut": GOOD[:-20],
    "empty": b"",
    "a text conflict": GOOD.replace(b"  \"names\"", b"<<<<<<< ours\n  \"names\""),
    "a list": b"[1, 2]",
    "null": b"null",
    "not UTF-8": GOOD.replace(b"P", b"\xff"),
    "nested without end": b"[" * 200_000,
    "nested too deeply": b'{"names": {}, "x": ' + b"[" * 600 + b"]" * 600 + b"}",
}


@pytest.mark.parametrize("bad", BROKEN.values(), ids=BROKEN)
def test_the_other_side_wins_over_a_broken_file_which_is_handed_back(bad):
    for base, good in ((GOOD, NEWER), (GOOD, GOOD), (None, NEWER), (b"{", NEWER)):
        got = merge_file("screens/main.json", base, bad, good, (ANNA, BOB), TABLE)
        assert got.data == good, base
        aside, = got.aside
        assert (aside.side, aside.data) == (ANNA, bad) and aside.why
        assert merge(base, bad, good).data == good


def test_two_broken_versions_are_the_callers_to_keep():
    assert not merge(GOOD, b"{", b"[").merged
    assert merge(GOOD, b"{", b"{").data == b"{", "the same on both sides: nothing to merge"


def test_deleted_here_and_broken_there():
    got = merge_file("screens/main.json", GOOD, None, b"{", (ANNA, BOB), TABLE)
    assert got.merged and got.data is None and got.aside[0].data == b"{"


def test_a_broken_base_is_no_base():
    got = merge(b"{", file(screen(chart(1, "P"), chart(2, "Q"))), GOOD)
    assert titles(json.loads(got.data)) == ["P", "Q"]


# --- the bytes ------------------------------------------------------------------------------------

def test_the_bytes_are_those_of_the_apps_own_writer():
    ours = screen(chart(1, "Kammer µ 😀"), names={"b": "2", "a": "1"}, extra=[1.0, 1e-05, []])
    theirs = screen(chart(1, "P"), gauge(2, "G"), names={"b": "2"})
    got = merge(file(screen(chart(1, "P"), names={"b": "2"})), file(ours), file(theirs))
    assert got.data == json.dumps({
        "format": 1,
        "panels": [chart(1, "Kammer µ 😀"), gauge(2, "G")],
        "routes": {},
        "names": {"a": "1", "b": "2"},
        "extra": [1.0, 1e-05, []]}, indent=2).encode()
    names = {"names": {"b": "ä", "a": {"y": 1, "x": 2}}, "zz": 1, "aa": 2}
    assert dump(NAMES, names) == (json.dumps(names, indent=2, sort_keys=True) + "\n").encode()


def test_windows_line_ends_only_when_every_side_has_them():
    def crlf(data):
        return data.replace(b"\n", b"\r\n")
    base, ours, theirs = (file(screen(chart(1, t), names=n)) for t, n in (
        ("P", {}), ("Water", {}), ("P", {"a": "line\nbreak"})))
    lf = merge(base, ours, theirs).data
    assert b"\r" not in lf
    assert merge(base, crlf(ours), theirs).data == lf
    assert merge(crlf(base), crlf(ours), crlf(theirs)).data == crlf(lf)
    assert merge(base, crlf(ours), crlf(theirs)).data == crlf(lf)
    deleted = merge(base, None, crlf(file(screen(chart(1, "Q")))))
    assert deleted.data.count(b"\n") == deleted.data.count(b"\r\n") > 0


def test_the_order_of_keys_in_the_input_does_not_matter():
    base = screen(chart(1, "P", state={"log": False}), names={"a": "1"}, x=1, y={"p": 1, "q": 2})
    ours = screen(chart(1, "Water", state={"log": False}), names={"b": "2", "a": "1"}, x=1,
                  y={"p": 1, "q": 3})
    theirs = screen(chart(1, "P", state={"log": True}), names={"a": "2"}, y={"q": 4, "p": 1})

    def turned(v):
        return {k: turned(v[k]) for k in reversed(v)} if isinstance(v, dict) else \
            [turned(x) for x in v] if isinstance(v, list) else v
    plain = merge(*map(file, (base, ours, theirs)))
    assert merge(*(file(turned(d)) for d in (base, ours, theirs))).data == plain.data


def test_the_locale_does_not_matter():
    import locale
    before = locale.setlocale(locale.LC_ALL)
    base, ours, theirs = (file(screen(names=n)) for n in ({}, {"ä": "1.5", "Z": "x"}, {"a": "y"}))
    plain = merge(base, ours, theirs).data
    try:
        for name in ("de_DE.UTF-8", "C.UTF-8", "C"):
            try:
                locale.setlocale(locale.LC_ALL, name)
            except locale.Error:
                continue
            assert merge(base, ours, theirs).data == plain
    finally:
        locale.setlocale(locale.LC_ALL, before)


# --- odd content ----------------------------------------------------------------------------------

ODD_PANELS = [
    None, 5, "chart-1", [], {}, {"id": None}, {"id": ""}, {"id": 3, "kind": "chart"},
    {"id": "chart-1"}, {"id": "chart-1", "kind": ["chart"]}, {"id": "chart-1", "kind": "chart"},
    {"id": "chart-1", "kind": "chart", "state": 7}, {"id": "a/[b]~", "kind": "gauge"},
    {"id": "chart-1", "kind": "chart", "title": None, "state": {"traces": [1]}},
]


@pytest.mark.parametrize("panels", [
    *([odd] for odd in ODD_PANELS), ODD_PANELS, "text", {"a": 1}, None, [[[]]]],
    ids=lambda p: json.dumps(p)[:40])
def test_content_no_schema_expects_never_stops_a_merge(panels):
    """And is still there afterwards, in the file or in a question."""
    base = screen(chart(1, "P"), chart(2, "Q"))
    odd = {**base, "panels": panels, "routes": {"a": "x", "b": [None, 3, "gauge-1"]},
           "names": [float("nan"), 1e999], "unit": float("inf")}
    theirs = screen(chart(1, "Water"), chart(2, "Q"), names={"a": "1"})
    for docs in ((base, odd, theirs), (odd, base, theirs), (odd, theirs, copy_of(odd) | {"n": 1})):
        got = merge(*map(file, docs))
        assert got.merged and b"Water" in got.data
    assert merge(file(base), file(odd), file(theirs)).data.count(b"NaN")


def test_one_odd_panel_is_one_question():
    base = screen(chart(1, "P"), chart(2, "Q"))
    ours = screen({"id": "chart-1", "kind": "chart", "title": "P", "state": 7}, chart(2, "Water"))
    theirs = screen(chart(1, "P", state={"log": True}), chart(2, "Q"), names={"a": "1"})
    got = merged(base, ours, theirs)
    assert titles(got) == ["P", "Water"] and got["names"] == {"a": "1"}
    assert [c["field"] for c in got["_conflicts"]] == ["panels[chart-1]/state"]


def test_an_id_that_is_there_twice():
    """The app shows one of them; the merge keeps both, each with its own edits."""
    base = screen(chart(1, "P"), chart(1, "Q"))
    got = merged(base, screen(chart(1, "P1"), chart(1, "Q")), screen(chart(1, "P"), chart(1, "Q1")))
    assert titles(got) == ["P1", "Q1"] and not asked(got)
    got = merged(base, screen(chart(1, "P"), chart(1, "Q1")), screen(chart(1, "P"), chart(1, "Q2")))
    assert [c["field"] for c in got["_conflicts"]] == ["panels[chart-1~+1]/title"]


@pytest.mark.parametrize("marks", [
    7, {"a": 1}, [None, 3, "x", {}], [{"field": 3, "values": []}],
    [{"field": "panels[chart-1]/title", "values": [None, {"value": {"a": 1}}, {"by": 5}]}],
    [{"field": "panels[chart-1]/state/y_min+y_max", "in_force": 3, "values": [{"value": 4}]}],
    [{"field": "][/~", "label": 3, "values": [{"deleted": True, "at": 9}, {"kept": 1}]}],
    [{"field": "routes[~>gauge-1]", "in_force": {}, "values": [{"value": {}}, {"value": "a"}]}],
    [{"rule": "x", "files": 3}, {"rule": 5}],
], ids=lambda m: json.dumps(m)[:50])
def test_damaged_entries_never_stop_a_merge(marks):
    base = screen(chart(1, "P"), routes={"a": ["gauge-1"]}, _conflicts=marks)
    ours = screen(chart(1, "Water"), routes={"b": ["gauge-1"]}, _conflicts=marks)
    got = merge(file(base), file(ours), file({**base, "names": {"a": "1"}}))
    assert titles(json.loads(got.data)) == ["Water"]
    assert json.loads(got.data)["routes"] == {"b": ["gauge-1"]}


def test_a_question_whose_newest_answer_is_not_in_force():
    """Nobody writes that; it must not cost the input its channel."""
    doc = screen(routes={"a": ["gauge-1"]}, _conflicts=[
        {"field": "routes[~>gauge-1]", "in_force": "a", "values": [
            {"value": "a", "at": "2026"}, {"value": "elsewhere", "at": "2027"}]}])
    got = merged(screen(), doc, doc | {"note": "x"})
    assert sum(got["routes"].values(), []) == ["gauge-1"]


@pytest.mark.parametrize("where", [
    '{"x": %s}', '{"panels": [%s]}', '{"panels": [{"id": "chart-1", "kind": "chart", "title": %s}]}',
    '{"panels": [{"id": "chart-1", "kind": %s}]}', '{"panels": [{"id": %s}]}',
    '{"panels": [{"id": "chart-1", "kind": "chart", "state": {"traces": %s}}]}',
    '{"routes": {"a": %s}}', '{"routes": {"a": ["gauge-1", %s]}}', '{"tree": %s}',
    '{"_conflicts": %s}', '{"note": 1, "_conflicts": [{"field": "note", "in_force": 1,'
                          ' "values": [{"value": %s}, {"value": 1}]}]}'])
def test_a_deeply_nested_value_with_little_of_the_stack_left(where):
    def deep(end):
        return (where % ('{"a": [' * 240 + end + "]}" * 240)).encode()

    def with_little_stack(levels):
        if levels:
            return with_little_stack(levels - 1)
        got = merge(deep("1"), deep("2"), deep("3"))
        assert merge(deep("1"), got.data, deep("3")).merged and check({"x": got.data}, []) == {}
        return got
    assert with_little_stack(sys.getrecursionlimit() - 250).merged


def test_a_large_layout_is_fast_enough_for_a_sync():
    """A file of 200 KB may take 100 ms, and takes about half of that here. The test
    allows for a slow and busy machine."""
    def doc(who, every):
        panels = [chart(n, f"Channel {n}" if n % every else f"{who} {n}",
                        state={"log": False, "y_min": 0.0, "y_max": float(n),
                               "traces": {f"device-{n}/{i}": f"trace {i}" for i in range(4)}})
                  for n in range(400)]
        routes = {f"device-{n}/{i}": [f"chart-{n}"] for n in range(400) for i in range(4)}
        return file(screen(*panels, routes=routes, names={who: "x"}))
    base, ours, theirs = doc("base", 1000), doc("Anna", 7), doc("Bob", 5)
    assert 200_000 < len(base) < 250_000
    best = 9.0
    for _ in range(3):
        start = time.perf_counter()
        got = merge_file("screens/main.json", base, ours, theirs, (ANNA, BOB), TABLE)
        best = min(best, time.perf_counter() - start)
    assert 5 < len(got.conflicts) < 30
    assert best < 0.5, f"{best * 1000:.0f} ms"


def test_ten_thousand_panels():
    def doc(who):
        return file(screen(*(chart(n, who if n % 50 == 0 else "x") for n in range(10_000)),
                           routes={"a": [f"chart-{n}" for n in range(10_000)]}))
    start = time.perf_counter()
    got = merge(doc("P"), doc("Anna"), doc("Bob"))
    again = merge(doc("P"), got.data, doc("Bob"))
    assert len(got.conflicts) == 200 and again.data == got.data
    assert time.perf_counter() - start < 30, "not quadratic"


# --- rules across files ------------------------------------------------------------------------------

def _labels(docs):
    by_label = {}
    for path, doc in docs.items():
        if isinstance(doc.get("label"), str):
            by_label.setdefault(doc["label"], []).append(
                Place(path, "label", f'Campaign "{doc["label"]}" > label', doc["label"]))
    return [group for group in by_label.values() if len(group) > 1]


UNIQUE = Rule("campaign labels are unique", "campaigns/*/campaign.json", _labels)


def test_a_rule_across_files_marks_every_file_of_a_clash_until_it_is_over():
    a, b, c = (f"campaigns/{x}/campaign.json" for x in "abc")
    tree = {a: file({"id": "a", "label": "Bake-out"}), b: file({"id": "b", "label": "Bake-out"}),
            c: file({"id": "c", "label": "Leak test"}), "names.json": b"{", "x.png": b"\x89"}
    out = check(tree, [UNIQUE], TABLE)
    assert set(out) == {a, b}
    assert json.loads(out[a])["_conflicts"] == [{
        "field": "label", "label": 'Campaign "Bake-out" > label',
        "rule": "campaign labels are unique", "in_force": "Bake-out", "files": [b]}]
    assert check(dict(reversed(tree.items())), [UNIQUE], TABLE) == out
    tree |= out
    assert check(tree, [UNIQUE], TABLE) == {}, "nothing new, nothing written"
    tree[b] = file({**json.loads(tree[b]), "label": "Cool-down"})
    assert check(tree, [UNIQUE], TABLE) == {
        a: file({"id": "a", "label": "Bake-out"}), b: file({"id": "b", "label": "Cool-down"})}


def test_the_entry_of_a_rule_lives_beside_the_questions_of_the_file():
    a, b = (f"campaigns/{x}/campaign.json" for x in "ab")
    base, ours, theirs = (file({"id": "a", "label": x}) for x in ("P", "Bake-out", "Bake out"))
    question = merge(base, ours, theirs, a).data
    tree = {a: question, b: file({"id": "b", "label": "Bake out"})}
    marked = check(tree, [UNIQUE], TABLE)[a]
    assert [e.get("rule") for e in json.loads(marked)["_conflicts"]] == [
        None, "campaign labels are unique"]
    # a merge of that one file carries it, and check takes it away
    got = merge(marked, file({**json.loads(marked), "id": "a2"}),
                file({**json.loads(marked), "label": "Leak test"}), a)
    entry, = got.conflicts
    assert entry["rule"] == "campaign labels are unique"
    assert check({a: got.data}, [UNIQUE], TABLE) == {a: file({"id": "a2", "label": "Leak test"})}
    # one that a side has taken away already does not come back with the other
    done = file({"id": "a", "label": "Cool-down"})
    assert not merge(marked, done, file({**json.loads(marked), "id": "a2"}), a).conflicts


def test_a_rule_keeps_the_line_ends_of_a_file():
    tree = {f"campaigns/{x}/campaign.json": file({"id": x, "label": "L"}).replace(b"\n", end)
            for x, end in (("a", b"\r\n"), ("b", b"\n"))}
    a, b = check(tree, [UNIQUE], TABLE).values()
    assert a.count(b"\n") == a.count(b"\r\n") > 5 and b"\r" not in b



def test_what_an_old_version_could_not_know_is_put_back_into_its_file():
    """The theme of an export came with 1.4.5: 1.4.4 leaves it out when it saves a layout, and
    that is no edit."""
    def layout(dpi, **theme):
        return file({"layout": {"export_default": {"width": 1600, "height": 0, "dpi": dpi, **theme}}})
    path, before, after = "layouts/X.json", layout(96, theme="dark"), layout(300)
    side = Side(1.0, version="1.4.4")
    assert json.loads(completed(path, before, after, side)) == json.loads(layout(300, theme="dark"))
    # nothing to put back: the bytes as they are
    assert completed(path, layout(96), after, side) is after
    for data in (b"{", None):                               # broken, or deleted
        assert completed(path, before, data, side) is data
    assert completed(path, None, after, side) is after      # new
    assert completed("notes.md", b"one", b"two", side) == b"two"


# --- the package as others use it -------------------------------------------------------------------

def test_everything_in_the_table_of_the_app_is_a_kind():
    from ferrodac.core.sharedstate.table import TABLE as real
    for glob, kind in real:
        assert isinstance(kind, Kind) and "\\" not in glob
        assert (kind.name == TYPED) == (kind.schema is not None)


def test_the_names_the_package_exports():
    for name in sharedstate.__all__:
        assert hasattr(sharedstate, name)
