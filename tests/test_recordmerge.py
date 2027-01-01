"""``core/recordmerge``: a hub record merged into the files of a folder, and the record made
from them. Files are ``{relpath: bytes}`` here, nothing is on a disk."""

from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest
from sharedstate_files import file_of

from ferrodac.core import recordmerge as R
from ferrodac.core.projects import Project, _safe, canonical_layout
from ferrodac.core.sharedstate import (
    Side,
    classify,
    conflicts,
    dump,
    merge_file,
    open_conflicts,
)
from ferrodac.core.sharedstate.answer import keep
from ferrodac.core.sharedstate.conflicts import Claim
from ferrodac.net import convert
from tests.fleet.contents import T0, first_record, iso, layout_doc, open_marks, panel, slider
from tests.fleet.sim import wire

ME = Side(1_766_000_000.0, "", "Anna", "Durga", R.VERSION)
X = "layouts/X.json"


def record(version=6, **more):
    return {**first_record(), "version": version, **more}


def text(*names, **more):
    """A layout with a chart per name; the chart itself is told by its place."""
    return json.dumps({**layout_doc([
        panel(f"chart-{i}", f"b{i}", t) for i, t in enumerate(names, 1)]), **more}, indent=2)


def titles(files, rel=X):
    return [p["title"] for p in json.loads(files[rel])["layout"]["panels"]]


def take(base, rec, files, **more):
    """The three as {layout name: text}, the rest of the project is the same everywhere."""
    base, rec, files = (record(v, layouts=t) for v, t in ((5, base), (6, rec), (5, files)))
    return R.take_in(R.documents(files), R.documents(base), rec, ME, **more)


# --- what comes out: base / record / files (DESIGN) ---------------------------------------------------

A, B, C = text("a"), text("b"), text("c")
HALF = A[:40]


@pytest.mark.parametrize("base, theirs, ours, result, asks", [
    ("", A, "", ["a"], False),              # a new layout
    (A, "", A, None, False),                # deleted there
    (A, "", B, ["b"], True),                # deleted there, changed here: it stays, and asks
    (A, A, "", None, False),                # deleted here
    (A, B, "", ["b"], True),                # deleted here, changed there: it comes back
    (A, B, A, ["b"], False),                # changed there
    (A, A, B, ["b"], False),                # changed here
    (A, B, B, ["b"], False),                # the same on both sides
    ("", A, A, ["a"], False),
    (A, B, C, ["c"], True),                 # both: one is in force, both are in the question
], ids=range(10))
def test_one_layout(base, theirs, ours, result, asks):
    got = take(*({"X": t} if t else {} for t in (base, theirs, ours)))
    assert (titles(got.files) if X in got.files else None) == result
    assert bool(got.asked) == bool(open_marks(got.files)) == asks and not got.aside
    if asks:
        assert all(t[0] in str(open_marks(got.files)) for t in ("a", "b") if t in str(ours + theirs))


def test_a_layout_that_was_renamed_there_and_edited_here():
    """A record knows a renamed layout as one that went and one that came."""
    got = take({"X": A}, {"Y": A}, {"X": B})
    assert titles(got.files) == ["b"] and titles(got.files, "layouts/Y.json") == ["a"]
    assert len(got.asked) == 1


def test_a_new_chart_on_both_sides():
    """They have the same id, and are two."""
    got = take({"X": A}, {"X": text("a", "theirs")}, {"X": text("a", "ours")})
    assert sorted(titles(got.files)) == ["a", "ours", "theirs"] and not got.asked
    ids = [p["id"] for p in json.loads(got.files[X])["layout"]["panels"]]
    assert len(set(ids)) == 3
    renamed = got.renamed.get(X, {}).get("panels", {})
    assert set(renamed) <= {"chart-2"}      # (whose id is a new one, the ids decide)


@pytest.mark.parametrize("base, theirs, ours, result, aside", [
    (A, B, HALF, B, HALF),                  # ours: the record's, our bytes are put aside
    ("", B, HALF, B, HALF),
    (A, HALF, C, C, HALF),                  # the record's: ours, which goes up and repairs it
    (A, HALF, HALF + " ", HALF, HALF + " "),        # neither: what everybody has
    (A, A, HALF, A, HALF),                  # it is repaired although nobody changed it
], ids=str.split("ours new_and_ours theirs neither ours_alone"))
def test_a_layout_that_cannot_be_read(base, theirs, ours, result, aside):
    old, new = (record(v, layouts={"X": t} if t else {}) for v, t in ((5, base), (6, theirs)))
    files = {**R.documents(old), X: ours.encode()}
    got = R.take_in(files, R.documents(old), new, ME)
    if result == HALF:
        assert got.files[X] == HALF.encode()
    else:
        assert titles(got.files) == titles({X: result.encode()})
    assert [(rel, raw) for rel, raw, _why in got.aside] == [(X, aside.encode())]
    # and it is never news: an unreadable file is neither an edit nor a deletion
    assert not R.news({**R.documents(new), X: HALF.encode()}, new, own=True)
    assert R.record_of({**R.documents(new), X: HALF.encode()}, new, 7)["layouts"] == new["layouts"]


def test_names_that_differ_only_in_case_are_two_layouts():
    """Here. What a disk makes of them is recordstate's."""
    got = take({"Main": A}, {"Main": A, "main": B}, {"Main": C})
    assert titles(got.files, "layouts/Main.json") == ["c"]
    assert titles(got.files, "layouts/main.json") == ["b"]


def test_a_channel_that_stands_twice_counts_once():
    """git's line merge makes that of two equal additions. Deleted there, it is gone."""
    rec, twice = record(5), b'{"sources": [{"key": "s0"}, {"key": "s1"}, {"key": "s0", "l": 1}]}'
    files = {**R.documents(rec), "sources.json": twice}
    assert R.record_of(files, rec, 6)["sources"] == ["s0", "s1"]
    got = R.take_in(files, R.documents(record(5, sources=["s0", "s1"])),
                    record(sources=["s1", "s3"]), ME)
    assert R.record_of(got.files, rec, 7)["sources"] == ["s1", "s3"]


def test_an_arrangement_that_only_a_record_has_lost():
    """A 1.4.0 has written the layout without it, and git has brought that here."""
    arranged = {"arrangement": {"shared_at": "2026-12-20T10:00:00+00:00", "areas": {}}}
    got = take({"X": text("a", "b", **arranged)}, {"X": text("a", "theirs", **arranged)},
               {"X": text("ours", "b")})
    assert titles(got.files) == ["ours", "theirs"]
    assert "arrangement" in json.loads(got.files[X])


# --- nothing of our own: exactly the record --------------------------------------------------------------

NAMES = ["Main", "ä ö", "a.b", "x (copy)", " lead", "CON", "läyout—dash", "a_b", "..hidden",
         "Trailing.", "main"]


def some_files(rng):
    """A folder as anybody may have left it: other line ends, a byte order mark, numbers and
    texts of every kind, keys nobody knows."""
    files = {}
    for name in rng.sample(NAMES, rng.randrange(5)):
        doc = layout_doc([panel(f"chart-{i}", f"b{i}", rng.choice(
            ["t", "ä\u2028", "\U0001f600", 'a\\"b', "\x00x"])) for i in range(1, rng.randrange(2, 5))])
        if rng.random() < .5:
            doc["later"] = rng.choice([1, 1.0, 1e300, -0.0, None, {}, [], "", True, 2 ** 70])
        raw = json.dumps(doc, indent=rng.choice([None, 2]), ensure_ascii=rng.random() < .5)
        raw = raw.replace("\n", "\r\n") if rng.random() < .3 else raw
        files[f"layouts/{_safe(name)}.json"] = \
            (b"\xef\xbb\xbf" if rng.random() < .1 else b"") + raw.encode()
    files["project.json"] = json.dumps({
        "id": "p0", "name": rng.choice(["n", "m"]), "version": 3, "created": "2026-12-01",
        "description": rng.choice(["", "d\r\ne"]), "favorites": {"windows": rng.choice([
            [], [{"name": "a", "t0": 0, "t1": 1}], [{"name": "", "t0": "5", "t1": 7}],
            [{"name": "a", "t0": 1766000000.123456789, "t1": None}]])},
        "span": rng.choice([None, {"t0": 1766000000, "t1": None},
                            {"t0": 1766000000.5, "t1": 1766000001}]),
        "git_remote": rng.choice(["", "http://h/g.git"]), "filters": {"a": 1}}).encode()
    if rng.random() < .8:
        files["sources.json"] = json.dumps({"sources": rng.choice([
            [], [{"key": "b"}, {"key": "a"}], [{"key": "a", "x": 1}], ["a", "b"]])}).encode()
    return files


def test_a_record_is_the_same_after_the_network_and_after_the_hub(tmp_path):
    """No news in what comes back, else every bench would answer it."""
    rng = random.Random(1)
    (tmp_path / "a").touch()
    one_file = (tmp_path / "A").exists()            # as on Windows; the hub runs on Linux
    for i in range(200):
        files = some_files(rng)
        if one_file and "layouts/Main.json" in files:
            files.pop("layouts/main.json", None)
        rec = R.record_of(files, {"git_remote": ""}, 4)
        back = wire(rec)
        hub = Project(str(tmp_path / str(i)))       # as the hub stores a record
        hub.apply_record(rec)
        again = wire(Project(hub.path).to_record())
        for r in (back, again):
            assert not R.news(files, r, own=True), files
            # and what a bench makes of it says the same
            assert not R.news(R.documents(r), r, own=True)


def test_a_bench_with_nothing_of_its_own_has_exactly_the_record():
    """So it has no reason to answer. What a record does not carry stays: also a campaign
    and an address, when it comes without them. (Nobody can take those away; it is a hub from
    before there were campaigns that leaves them out.)"""
    rng, more = random.Random(2), {"source_names.json": b'{"names": {"a": "A"}}'}
    for _ in range(200):
        old, new = (wire(R.record_of(some_files(rng), {}, v)) for v in (5, 6))
        files = {**R.documents(old), **more}
        meta = json.loads(files["project.json"])
        files["project.json"] = json.dumps({**meta, "filters": {"a": 1}}).encode()
        got = R.take_in(files, R.documents(old), new, ME)
        for keys in (("span_t0", "span_t1"), ("git_remote",)):
            if keys[0] not in new:
                new = {**new, **{k: old[k] for k in keys if k in old}}
        assert not R.news(got.files, new, own=True) and not got.asked and not got.aside
        assert got.files.keys() == R.documents(new).keys() | more.keys()
        for rel, raw in R.documents(new).items():
            if R.is_layout(rel):
                assert json.loads(got.files[rel]) == json.loads(raw.decode("utf-8-sig"))
        assert got.files["source_names.json"] == more["source_names.json"]
        assert json.loads(got.files["project.json"])["filters"] == {"a": 1}


@pytest.mark.parametrize("version", ["1.4.0", "1.4.6"])
@pytest.mark.parametrize("name", ["record.json", "record_cleared.json"])
def test_records_of_released_versions(version, name):
    """As the hub has them, and the folders that hold them."""
    rec = json.loads(file_of(version, "hub", name))
    for r in (rec, wire(convert.project_from_proto(convert.project_to_proto(rec)))):
        assert not R.news(R.documents(r), rec, own=True)
    folder = {n: file_of(version, "hub", n) for n in ("project.json", "sources.json")}
    folder.update({k: v for k, v in R.documents(rec).items() if R.is_layout(k)})
    assert bool(R.news(folder, rec, own=True)) == (name == "record_cleared.json")
    new = {**rec, "version": 99, "name": "another"}
    got = R.take_in(folder, R.documents(rec) if name == "record.json" else folder, new, ME)
    assert not R.news(got.files, new, own=True)


# --- documents and records ---------------------------------------------------------------------------------

def test_a_record_of_strange_files():
    """What git brings may be anything. It must not stop the bench, nor delete anything."""
    last = record(5)
    good = R.documents(last)
    for odd in (b"[]", b"3", b'"x"', b"null", b"", b"{", b"\xff\xfe", b"[" * 5000):
        for rel in ("project.json", "sources.json", "layouts/Main.json"):
            files = {**good, rel: odd}
            assert not R.news(files, last, own=True), (rel, odd)
            rec = R.record_of(files, last, 6)
            assert (rec["id"], rec["name"], rec["sources"]) == ("p0", "n0", ["s0", "s1", "s2"])
            R.take_in(files, good, record(name="new"), ME)
    meta = {"id": "p0", "name": 5, "favorites": [1], "span": "x", "created": None,
            "description": {"a": 1}, "git_remote": 7}
    rec = R.record_of({"project.json": json.dumps(meta).encode(),
                       "sources.json": b'{"sources": [null, 5, {"key": 6}, {"x": 1}]}'}, last, 6)
    assert wire(rec) and rec["name"] == "5" and rec["windows"] == [] and rec["sources"] == ["5", "6"]
    windows = {"favorites": {"windows": [1, {"name": 3, "t0": "x", "t1": [1]}, {"t0": 10 ** 400}]}}
    rec = R.record_of({"project.json": json.dumps(windows).encode()}, last, 6)
    assert wire(rec)["windows"] and rec["windows"][0] == {"name": "3", "t0": 0.0, "t1": 0.0}


def test_no_channel_list_is_an_empty_one_and_a_damaged_one_says_nothing():
    last = record(5)
    files = {r: v for r, v in R.documents(last).items() if r != "sources.json"}
    assert R.record_of(files, last, 6)["sources"] == []
    for odd in (b'{"sources": 3}', b'{"other": []}'):
        assert R.record_of({**files, "sources.json": odd}, last, 6)["sources"] == last["sources"]


def test_a_password_in_the_address_does_not_get_into_a_record():
    last = record(5)
    files = R.documents({**last, "git_remote": "https://anna:secret@hub/git/p0.git"})
    assert "secret" not in str(R.record_of(files, last, 6))
    assert not R.news(R.documents(last), last, own=True)
    # and a folder without an address does not take it from the others
    assert R.record_of(R.documents({**last, "git_remote": ""}), last, 6)["git_remote"]


def test_an_empty_record_speaks_of_nothing():
    """A project that was made here, and no hub has answered yet."""
    assert R.documents({}) == R.documents({"version": 0}) == {}
    assert R.news(R.documents(record(5)), {"version": 0})


# --- news ----------------------------------------------------------------------------------------------------

def test_what_is_no_news():
    rec = record(5)
    files = R.documents(rec)
    doc = json.loads(files["layouts/Main.json"])
    doc["layout"] = dict(reversed(doc["layout"].items()))
    raw = b"\xef\xbb\xbf" + json.dumps(doc).replace("{", "{\r\n").encode()
    assert not R.news({**files, "layouts/Main.json": raw}, rec, own=True)
    one = files["layouts/Main.json"].replace(b"1.0", b"1")
    assert not R.news({**files, "layouts/Main.json": one}, rec)
    assert not R.news({**files, "source_names.json": b'{"names": {"a": "b"}}'}, rec, own=True)
    meta = json.loads(files["project.json"])
    assert not R.news({**files, "project.json": json.dumps(
        {**meta, "version": 77, "modified": "x", "filters": {"a": 1}}).encode()}, rec, own=True)


@pytest.mark.parametrize("what, change", [
    ("slider", lambda d: d["layout"]["panels"][-3]["state"].update(pos=.7)),
    ("toggle", lambda d: d["layout"]["panels"][-2]["state"].update(on=True)),
    ("group box", lambda d: d["layout"]["panels"][-1]["state"].update(dock="BBBB")),
    ("order", lambda d: d["layout"]["panels"].reverse()),
])
def test_what_1_4_6_compares_is_news_only_after_an_edit_here(what, change):
    """A slider that was moved goes up with the user's edit. That it stands elsewhere is no
    reason to publish: two benches would answer each other for ever."""
    doc = layout_doc([panel("chart-1", "b1", "a"), panel("chart-2", "b2", "b"), slider(.1),
                      {"id": "toggle-1", "kind": "toggle", "title": "H",
                       "state": {"on": False, "label": "On"}},
                      {"id": "group-1", "kind": "group", "title": "G", "state": {"dock": "AAAA"}}])
    rec = record(5, layouts={"X": json.dumps(doc)})
    before = canonical_layout(doc["layout"])
    change(doc)
    files = {**R.documents(rec), X: json.dumps(doc).encode()}
    assert not R.news(files, rec)
    assert R.news(files, rec, own=True) == ([X] if canonical_layout(doc["layout"]) != before else [])


def test_an_arrangement_and_an_address_are_news_only_after_an_edit_here():
    rec = record(5, layouts={"X": A})
    doc = {**json.loads(A), "arrangement": {"shared_at": "2026-12-20T10:00:00+00:00", "areas": {}}}
    files = {**R.documents(rec), X: json.dumps(doc).encode()}
    assert not R.news(files, rec) and R.news(files, rec, own=True) == [X]
    files = R.documents({**rec, "git_remote": "http://hub/other.git"})
    assert not R.news(files, rec) and R.news(files, rec, own=True) == ["project.json"]


# --- a publish whose answer never came ------------------------------------------------------------------------

@pytest.mark.parametrize("taken", [True, False])
def test_a_publish_that_may_be_in_the_record(taken):
    """The hub had taken our new chart, or not, a colleague has changed something since, and
    so have we. The chart is there once."""
    base = record(5, layouts={"X": text("a", "b")})
    sent = record(6, layouts={"X": text("a", "b", "ours")})
    rec = record(7, layouts={"X": text("theirs", "b", *["ours"] * taken)})
    files = {**R.documents(sent), X: text("a", "b", "ours, renamed").encode()}
    got = R.take_in(files, R.documents(base), rec, ME, sent=sent)
    assert titles(got.files) == ["theirs", "b", "ours, renamed"] and not got.asked


@pytest.mark.parametrize("ours_first", [False, True])
def test_what_names_a_reading_follows_its_new_id(ours_first):
    """The later one of the two gets a new id. A name that was given here is our reading's, also
    when it is the colleague's that is called otherwise from now on. Also through both steps:
    the hub did not take our reading, a colleague's has its id."""
    def layout(*readings):
        doc = layout_doc([panel("image-1", "b1", "a")])
        doc["layout"]["detectors"] = [{"id": "det1", "name": n, "sink": "image-1",
                                       "roi": [len(n), 2, 3, 4]} for n in readings]
        return json.dumps(doc)
    base, sent, rec = (record(v, layouts={"X": layout(*r)}) for v, r in (
        (5, []), (6, ["ours"]), (6, ["theirs"])))
    me = replace(ME, at=1.0 if ours_first else ME.at)
    sent["modified"] = iso(me.at)
    files = {**R.documents(sent), "source_names.json": b'{"names": {"cv/det1": "Chamber"}}'}
    for more in ({}, {"sent": sent}):
        got = R.take_in(files, R.documents(base), rec, me, **more)
        ids = {d["name"]: d["id"] for d in json.loads(got.files[X])["layout"]["detectors"]}
        assert set(ids) == {"ours", "theirs"} and (ids["ours"] == "det1") == ours_first
        assert json.loads(got.files["source_names.json"]) == {
            "names": {"cv/" + ids["ours"]: "Chamber"}}
        new = got.renamed.get(X, {}).get("reader", {})
        assert new.get("det1", "det1") == ids["ours"]


# --- the base of the next merge ---------------------------------------------------------------------------------

def test_two_benches_that_kept_the_same_chart_have_it_once():
    """Deleted at the hub, changed by both of them, and they come back one after the other."""
    base, gone = (record(v, layouts={"X": text(*t)}) for v, t in ((5, ["a", "b"]), (6, ["a"])))
    kept, bases = [], []
    for title in ("one", "two"):
        got = R.take_in({**R.documents(base), X: text("a", title).encode()},
                        R.documents(base), gone, ME)
        assert titles(got.files) == ["a", title] and len(got.asked) == 1
        kept.append(got.files)
        bases.append(R.next_base(R.documents(base), R.documents(gone), got.files))
        assert titles(bases[-1]) == ["a", "b"], "as both last had it"
    first = R.record_of(kept[0], gone, 7)
    got = R.take_in(kept[1], bases[1], first, ME)
    assert len(titles(got.files)) == 2 and any("one" in str(m) and "two" in str(m)
                                               for _rel, m in open_marks(got.files))


def test_a_whole_layout_that_was_kept_stays_in_the_base_too():
    base, gone = record(5, layouts={"X": A}), record(6, layouts={})
    files = {**R.documents(base), X: B.encode()}
    got = R.take_in(files, R.documents(base), gone, ME)
    assert R.next_base(R.documents(base), R.documents(gone), got.files)[X] == \
        R.documents(base)[X]
    clean = R.take_in(R.documents(base), R.documents(base), gone, ME)
    assert R.next_base(R.documents(base), R.documents(gone), clean.files) == R.documents(gone)


@pytest.mark.parametrize("ours, theirs", [(("a", "mine"), "open"), (("mine", "b"), "open"),
                                          (("mine", "b"), "answered"), (("a", "mine"), "answered")])
def test_an_edit_from_before_a_question_is_no_answer_to_it(ours, theirs):
    """Nor does it ask again what has been answered by the time our edit is heard: an edit of
    the very chart does, as it may be news to whoever has deleted it; one of another does not,
    nor does any when the chart stays."""
    base, gone = (record(v, layouts={"X": text(*t)}) for v, t in (
        (5, ["a", "b"]), (6, ["a"])))
    got = R.take_in({**R.documents(base), X: text("a", "kept").encode()},
                    R.documents(base), gone, ME)
    asks = R.record_of(got.files, gone, 7)          # the hub's record with the question
    # another bench has an unsent edit when that arrives
    here = R.take_in({**R.documents(base), X: text(*ours).encode()}, R.documents(base), asks, ME)
    assert titles(here.files)[0] == ours[0] and open_marks(here.files)
    after = R.next_base(R.documents(base), R.documents(asks), here.files)
    assert bool([m for _rel, m in open_marks(after) if m["field"].endswith("]")]) == \
        (ours[1] == "b")
    # its next merge must not see the question as answered by its edit
    if theirs == "open":
        later = {**R.record_of(got.files, asks, 8), "description": "by somebody else"}
        assert open_marks(R.take_in(here.files, after, later, ME).files)
    else:                                           # they have kept the chart, and are heard first
        doc = json.loads(got.files[X])
        who = Claim(None, iso(T0 + 50), "", "Ada", "ADA-PC")
        for trace in (1, 0) if ours[1] == "b" else (1,):    # (gone with the next merge there)
            answered = keep(classify(X).schema, doc, doc["_conflicts"], who)
            if not trace:
                answered.pop("_conflicts")
            files = {**got.files, X: json.dumps(answered).encode()}
            for sent in None, R.record_of(here.files, asks, 8):     # (ours was on its way, too)
                again = R.take_in(here.files, after, R.record_of(files, asks, 8), ME, sent)
                assert not [m for _rel, m in open_marks(again.files) if m["field"].endswith("]")]
                assert titles(again.files)[ours.index("mine")] == "mine"


@pytest.mark.parametrize("then", ["kept", "and typed into"])
def test_an_answer_stands_however_often_somebody_else_is_faster(then):
    """We have answered that a chart stays, and may have gone on to work in it. Two records in a
    row come before ours, both with the question: their PCs have not heard of the answer. It is
    not asked again."""
    base, gone = (record(v, layouts={"X": text(*t)}) for v, t in ((5, ["a", "b"]), (6, ["a"])))
    kept = R.take_in({**R.documents(base), X: text("a", "kept").encode()},
                     R.documents(base), gone, ME)
    asks = R.record_of(kept.files, gone, 7)
    doc = json.loads(kept.files[X])
    (mark,) = doc["_conflicts"]
    who = Claim(None, iso(T0 + 50), "", "Ada", "ADA-PC")
    files = {**kept.files, X: json.dumps(keep(classify(X).schema, doc, [mark], who)).encode()}
    assert open_marks(kept.files) and not open_marks(files)
    if then != "kept":
        doc = json.loads(files[X])
        doc["layout"]["panels"][1]["title"] = then
        files[X] = json.dumps(doc).encode()
    last = R.documents(asks)
    for version in (8, 9):
        sent = R.record_of(files, asks, version)
        faster = {**asks, "version": version, "description": f"by somebody else {version}"}
        got = R.take_in(files, last, faster, ME, sent)
        assert not open_marks(got.files) and titles(got.files) == ["a", then]
        last, files = R.next_base(last, R.documents(faster), got.files), got.files


def test_two_who_answer_differently_whether_a_chart_stays_are_asked():
    """We delete it, and Ada keeps it. Ours reaches the hub as a question once more, because a
    title had been typed into the chart meanwhile; then her answer comes, which is the later one.
    She has answered the question of before, and not that somebody has deleted it again."""
    base, gone = (record(v, layouts={"X": text(*t)}) for v, t in ((5, ["a", "b"]), (6, ["a"])))
    both = R.take_in({**R.documents(base), X: text("a", "kept").encode()},
                     R.documents(base), gone, ME)
    asks = R.record_of(both.files, gone, 7)
    ours = {**both.files, X: text("a").encode()}                            # (chosen: deleted)
    doc = json.loads(both.files[X])
    doc["layout"]["panels"][1]["title"] = "more"
    for m in doc["_conflicts"]:
        m["in_force"] = doc["layout"]["panels"][1]
        m["values"][-1]["at"] = iso(T0 + 40)
    typed = R.record_of({**both.files, X: json.dumps(doc).encode()}, asks, 8)
    me = replace(ME, at=T0 + 50)
    got = R.take_in(ours, R.documents(asks), typed, me)
    assert titles(got.files) == ["a", "more"] and open_marks(got.files)
    who = Claim(None, iso(T0 + 60), "", "Ada", "ADA-PC")
    answered = keep(classify(X).schema, doc, doc["_conflicts"], who)
    rec = R.record_of({**both.files, X: json.dumps(answered).encode()}, typed, 9)
    then = R.next_base(R.documents(asks), R.documents(typed), got.files)
    (mark,) = [m for _rel, m in open_marks(R.take_in(got.files, then, rec, me).files)]
    assert [("deleted" in v, v["by"]) for v in mark["values"]] == [(True, "Anna"), (False, "Ada")]


# --- what went away -----------------------------------------------------------------------------------------------

SHARED = {"arrangement": {"node": "panel"}, "panel_order": {"chart-1": ["u/ch2", "u/ch1"]}}


def asked():
    got = take({"X": text("a", **SHARED)}, {"X": text("b", **SHARED)}, {"X": text("c", **SHARED)})
    (_rel, mark), = open_marks(got.files)
    return got.files, mark


def test_a_question_that_an_older_version_has_dropped():
    """A 1.4.0-1.4.2 writes a layout without all that it does not know."""
    files, mark = asked()

    def without(*keys, title=None):
        doc = {k: v for k, v in json.loads(files[X]).items() if k not in keys}
        if title:
            doc["layout"]["panels"][0]["title"] = title
        return {**files, X: json.dumps(doc).encode()}
    old = without("_conflicts", *SHARED)
    # (``after`` is what the merge has made of it: what it left out is there again)
    for after in (without("_conflicts"), old):
        assert R.unanswered(files, after, old) == [(X, mark)]
        for one in SHARED:
            assert R.unanswered(files, after, without("_conflicts", one)) == [(X, mark)]
        # somebody has chosen the value in force, and the trace of that is gone
        assert R.unanswered(files, after, without("_conflicts")) == []
        assert R.unanswered(files, after, without(*SHARED)) == [], "it says what was chosen"
        assert R.unanswered(files, after, {}) == []
    assert R.unanswered(files, files, old) == R.unanswered(old, files, old) == []
    edited = without("_conflicts", *SHARED, title="decided")
    assert R.unanswered(files, edited, edited) == []
    assert R.unanswered(files, {r: v for r, v in files.items() if r != X}, old) == []
    assert R.unanswered(files, {**files, X: b"{half"}, {**files, X: b"{half"}) == []


def test_the_order_of_a_deleted_chart_says_nothing():
    """1.4.3 and later leave it out as well when the chart is gone."""
    files, _ = asked()
    doc = json.loads(files[X])
    del doc["_conflicts"]
    gone = json.loads(text("other", **SHARED))
    del gone["panel_order"]
    gone["layout"]["panels"][0]["id"] = "chart-7"
    assert R.unanswered(files, {X: json.dumps(doc).encode()}, {X: json.dumps(gone).encode()}) == []


# --- whose a value without a name is ------------------------------------------------------------

def nameless(rel, base, one, other):
    """The question of a merge of two benches, of which nobody knows a name."""
    kind = classify(rel)
    got = merge_file(rel, *(None if d is None else dump(kind, d) for d in (base, one, other)),
                     (Side(T0), Side(T0 + 60)))
    return got.data, [e for e in got.conflicts if "field" in e]


def gauge(**state):
    return {"id": "gauge-1", "kind": "gauge", "title": "G", "state": {
        "min": 0.0, "max": 100.0, "step": 0.0, "decimals": 1, "zones": "", "marker": None, **state}}


def doc_of(*panels, **routes):
    doc = layout_doc([*panels])
    doc["layout"]["routes"] = {k.replace("_", "/"): v for k, v in routes.items()}
    return doc


CHART = panel("chart-1", "b1", "a")
PROJECT = {"id": "p", "name": "P", "description": "", "favorites": {"windows": [
    {"name": "Bake", "t0": 1.0, "t1": 2.0}]}}


@pytest.mark.parametrize("rel, base, one, other", [
    (X, doc_of(CHART), doc_of({**CHART, "title": "one"}), doc_of({**CHART, "title": "two"})),
    (X, doc_of(gauge()), doc_of(gauge(max=10.0)), doc_of(gauge(max=20.0))),
    (X, doc_of(gauge()), doc_of(gauge(max=10.0)), doc_of(gauge(max=10.0, min=1.0))),
    (X, doc_of(gauge()), doc_of(gauge(max=10.0, zones="1:2")), doc_of(gauge(max=20.0))),
    (X, doc_of(gauge(max=5.0)), doc_of(gauge()), doc_of(gauge(max=7.0))),       # a default
    (X, doc_of(gauge()), doc_of(gauge(marker=5.0)), doc_of(gauge(marker=7.0))),
    (X, doc_of(gauge(), CHART, u_1=["gauge-1"], u_2=["chart-1"], u_3=["chart-1"]),
     doc_of(gauge(), CHART, u_2=["chart-1", "gauge-1"], u_3=["chart-1"]),
     doc_of(gauge(), CHART, u_2=["chart-1"], u_3=["chart-1", "gauge-1"])),
    (X, doc_of(CHART, gauge()), doc_of(gauge()), doc_of({**CHART, "title": "two"}, gauge())),
    (X, doc_of(CHART), None, doc_of({**CHART, "title": "two"})),
    (R.PROJECT, PROJECT, {**PROJECT, "name": "P 1"}, {**PROJECT, "name": "P 2"}),
    (R.PROJECT, PROJECT, {**PROJECT, "description": "1"}, {**PROJECT, "description": "2"}),
    (R.PROJECT, PROJECT, {**PROJECT, "span": {"t0": 1.0, "t1": 5.0}},
     {**PROJECT, "span": {"t0": 1.0, "t1": 7.0}}),
    (R.PROJECT, PROJECT, {**PROJECT, "favorites": {"windows": []}},
     {**PROJECT, "favorites": {"windows": [{"name": "Bake", "t0": 1.0, "t1": 3.0}]}}),
    (R.SOURCES, {"sources": [{"key": "a"}]}, {"sources": []}, {"sources": [{"key": "b"}]}),
], ids=["title", "range", "half of a range", "and more", "a default", "marker", "channel", "a chart is deleted",
        "a layout is deleted", "name", "description", "campaign", "bookmark", "all channels"])
def test_each_bench_finds_its_own_value(rel, base, one, other):
    """Two benches, and a third one that has merged what the hub had of both of them: it
    could not say who they are."""
    raw, entries = nameless(rel, base, one, other)
    (entry,) = entries
    claims = {c.key for m in conflicts.read({"_conflicts": [entry]}).values()
              for c in m.claims.values()}
    files = [{} if d is None else {rel: json.dumps(d).encode()} for d in (base, one, other)]
    found = [R.typed_here(rel, raw, entry, [[r, path, new, [], T0] for (r, path), (_old, new)
                                            in R.changes(files[0], f).items()])
             for f in files[1:]]
    assert [len(f) for f in found] == [1, 1] and {*found[0], *found[1]} == claims
    assert R.typed_here(rel, raw, entry, []) == []
    assert R.typed_here(rel, raw, entry, [["layouts/Y.json", p, n] for (_r, p), (_o, n)
                                          in R.changes(files[0], files[1]).items()]) == []
    named = json.loads(json.dumps(entry))
    for v in named["values"]:
        v["by"] = "Ben"
    assert R.typed_here(rel, raw, named, [[r, path, new] for (r, path), (_old, new)
                                          in R.changes(files[0], files[1]).items()]) == []


def test_changes_one_entry_per_thing():
    a = R.documents(record(5, layouts={"X": text("a", "b"), "Y": A}))
    b = R.documents(record(6, layouts={"X": text("a2"), "Z": A}, name="n1",
                           sources=["s0", "s1", "s2", "s3"], windows=[]))
    got = {(rel, path[-1] if path else ""): v for (rel, path), v in R.changes(a, b).items()}
    assert got == {
        (X, "title"): ('"a"', '"a2"'), (X, "0 chart-2"): ('"b"', None),
        ("layouts/Y.json", ""): ("there", None), ("layouts/Z.json", ""): (None, "there"),
        ("project.json", "name"): ('"n0"', '"n1"'), ("sources.json", "0 s3"): (None, "s3"),
        **{("project.json", path[-1]): v for (rel, path), v in R.changes(a, b).items()
           if "windows" in path}}
    assert R.changes(a, a) == {}
    for (rel, path), (old, new) in R.changes(a, b).items():
        assert (R.value(a, rel, path), R.value(b, rel, path)) == (old, new)


def test_what_a_record_has_taken_back():
    """``mine``: a chart that was renamed twice, one that was made, a layout, one deleted."""
    now = {"X": text("two", "made", "x"), "New": A}
    title = next(p for (_r, p) in R.changes(*(R.documents(record(layouts={"X": text(t)}))
                                              for t in "ab")))
    made = next(p for (_r, p) in R.changes(*(R.documents(record(layouts={"X": text(*t)}))
                                             for t in (["a"], ["a", "made"]))))
    mine = [[X, title, '"two"', ['"zero"', '"one"'], 1.0], [X, made, '"made"', [None], 1.0],
            ["layouts/New.json", (), "there", [None], 1.0],
            ["layouts/Old.json", (), None, ["there"], 1.0]]

    def after(**layouts):
        docs = R.documents(record(layouts=layouts))
        left, undone = R.taken_back(mine, docs, docs)
        return [row[2] for row in left], [(rel, new, there) for rel, _p, new, there in undone]
    assert after(**now) == ([row[2] for row in mine], [])
    assert after(X=text("one", "made"), New=A)[1] == [(X, '"two"', '"one"')]
    assert after(X=text("other", "made"), New=A)[1] == []           # an ordinary next edit
    assert after(X=text("two", "by another name"), New=A)[1] == []  # it is still there
    assert after(X=text("two"), New=A)[1] == [(X, '"made"', None)]
    assert after(X=now["X"])[1] == [("layouts/New.json", "there", None)]
    assert after(**now, Old=A)[1] == [("layouts/Old.json", None, "there")]
    # it is noted only when the folder has it so, too
    docs = R.documents(record(layouts={"X": text("one", "made"), "New": A}))
    assert R.taken_back(mine, docs, R.documents(record(layouts=now)))[1] == []


def test_what_is_known_of_our_name_after_another_one():
    """A question about the name of the project only comes by git, later: ours has to be known then.
    But it is replaced, so that the name of before is there once more is no news about it."""
    path = next(p for (rel, p) in R.changes(*(R.documents(record(name=n)) for n in "ab"))
                if rel == "project.json")
    mine = [["project.json", path, '"ours"', ['"before"'], 1.0]]

    def after(name, mine):
        docs = R.documents(record(name=name))
        return R.taken_back(mine, docs, docs)
    assert after("ours", mine) == (mine, [])
    assert after("before", mine) == ([], [("project.json", path, '"ours"', '"before"')])
    left, undone = after("another", mine)
    assert [row[2] for row in left] == ['"ours"'] and not undone
    assert after("before", left) == (left, [])


def test_a_gauge_and_its_channel_are_one_change():
    """Whoever deletes a gauge takes its channel off. When a record puts it back, or asks about
    it, that is one thing for him and not two, with one that no question names."""
    had = doc_of(gauge(), CHART, u_1=["chart-1", "gauge-1"], u_2=["chart-1"])
    now = doc_of(CHART, u_1=["chart-1"])
    a, b = ({X: json.dumps(d).encode()} for d in (had, now))
    mine = [(rel, path, new, [old], T0) for (rel, path), (old, new) in R.changes(a, b).items()]
    routes = {row[1]: row for row in mine if row[1][1] == "routes"}
    item, own, other = (("layout", "panels", "0 gauge-1"), ("layout", "routes", "u/1"),
                        ("layout", "routes", "u/2"))
    assert {row[1] for row in mine} == {item, own, other}
    left, undone = R.taken_back(mine, a, a)
    assert (left, [u[1] for u in undone]) == ([], [item, other])

    raw, (entry,) = nameless(X, had, now, doc_of(gauge(max=5.0), CHART, u_1=["chart-1", "gauge-1"],
                                                 u_2=["chart-1"]))
    assert entry["field"] == "layout/panels[gauge-1]"
    about = {path for path, (_r, _p, new, (old,), _t) in routes.items()
             if R.is_about(X, raw, entry, path, (new, old))}
    assert about == {own} and not R.is_about(X, raw, entry, own)

    # two have given the gauge another channel: a question about that, and about no other channel
    raw, (entry,) = nameless(X, had, *(
        doc_of(gauge(), CHART, u_1=["chart-1"], u_2=["chart-1"], **{u: ["gauge-1"]})
        for u in ("u_3", "u_4")))
    assert entry["field"] == "layout/routes[~>gauge-1]"
    assert {path for path, (_r, _p, new, (old,), _t) in routes.items()
            if R.is_about(X, raw, entry, path, (new, old))} == {own}



def test_the_same_input_gives_the_same_bytes():
    """On every bench: this is why two that merge the same things have the same after it."""
    rng = random.Random(3)
    for _ in range(50):
        base, files = some_files(rng), some_files(rng)
        rec = wire(R.record_of(some_files(rng), {"git_remote": ""}, 9))
        one = R.take_in(files, base, rec, ME)
        R.facts.cache_clear()
        other = R.take_in(dict(reversed(files.items())), dict(reversed(base.items())), rec, ME)
        assert one.files == other.files and one.asked == other.asked
        for rel, raw in one.files.items():
            if R.is_layout(rel) and b"_conflicts" in raw:
                assert open_conflicts(R._schema(rel), json.loads(raw)) is not None


# --- what it costs ---------------------------------------------------------------------------------

def test_a_layout_that_is_the_same_everywhere_is_not_merged(monkeypatch):
    """Most are, and to read one of 200 KB takes a millisecond of the only thread that Python
    runs at a time: the user interface waits for it."""
    base = {f"L{i}": text(f"t{i}", "u") for i in range(8)}
    base["Q"] = take({"X": A}, {"X": B}, {"X": C}).files[X].decode()    # it has a question
    merged = []
    real = R.merge_file
    monkeypatch.setattr(R, "merge_file", lambda rel, *a: (merged.append(rel), real(rel, *a))[1])
    got = take(base, {**base, "L3": text("new", "u")}, {**base, "L5": text("t5", "mine")})
    assert [r for r in merged if R.is_layout(r)] == [f"layouts/{n}.json" for n in ("L3", "L5", "Q")]
    assert [rel for rel, _entry in got.asked] == ["layouts/Q.json"]
    want = R.documents(record(layouts={**base, "L3": text("new", "u"), "L5": text("t5", "mine")}))
    assert {r: v for r, v in got.files.items() if R.is_layout(r)} == \
        {r: v for r, v in want.items() if R.is_layout(r)}


def test_a_big_record_goes_on_the_wire_without_a_search_through_its_layouts(monkeypatch):
    """The user's edit is published on the thread of the user interface. The message is the one
    that json_format makes, for any record."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from google.protobuf import json_format
    real, seen = json_format.ParseDict, []
    monkeypatch.setattr(json_format, "ParseDict", lambda js, *a, **k: (
        seen.append(js), real(js, *a, **k))[1])
    for rec in (record(layouts={"X": A, "Größe": '{"a": "\u00e9 \U0001f321"}'}), record(layouts={}),
                {"id": "p", "version": 3, "deleted": True}, {**record(), "unknown": 1}):
        got = convert.project_to_proto(rec)
        assert "layouts" not in seen.pop()
        assert got == real(rec, pb.Project(), ignore_unknown_fields=True)
        assert convert.project_from_proto(got).get("layouts", {}) == rec.get("layouts", {})
    with pytest.raises(UnicodeEncodeError):             # half a character is still refused
        convert.project_to_proto(record(layouts={"X": '"\ud800"'}))
