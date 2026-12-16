"""The arrangement model (DESIGN §8.5.3, §8.5.4): Qt-free.

Canonical form, validation and limits; prune, place extras and cells against
hand-computed fractions; the diff tolerance; structure merges; the per-machine store;
and the pure-Python decoder of Qt's saveState() blob against golden blobs that Qt
wrote (tests/data/arrangement_golden.json).
"""

import json
import math
import os

import pytest

from ferrodac.core import arrangement as A

GOLDEN = os.path.join(os.path.dirname(__file__), "data", "arrangement_golden.json")


def _tree(node, groups=None, **areas):
    t = {"format": 1, "areas": {"top": {"size": 1.0, "node": node}} if node else {},
         "groups": groups or {}}
    for name, (size, n) in areas.items():
        t["areas"][name] = {"size": size, "node": n}
    return t


def P(pid):
    return {"panel": pid}


def h(sizes, *items):
    return {"split": "h", "sizes": list(sizes), "items": list(items)}


def v(sizes, *items):
    return {"split": "v", "sizes": list(sizes), "items": list(items)}


def rows(*ids, group=None, kind="numeric"):
    return [(pid, kind, group) for pid in ids]


# -- canonical form and signature ------------------------------------------------------

def test_canonical_form_flattens_collapses_and_rounds():
    nested = h([0.5, 0.5], P("a"), h([0.5, 0.5], P("b"), P("c")))
    flat = h([0.5, 0.25, 0.25], P("a"), P("b"), P("c"))
    assert A.canonical(_tree(nested)) == A.canonical(_tree(flat))
    assert A.signature(_tree(nested)) == A.signature(_tree(flat))
    assert A.canonical_node(v([1.0], P("a"))) == P("a")                 # one child
    assert A.canonical_node({"tabs": ["a"], "current": "a"}) == P("a")
    thirds = A.canonical_node(h([1, 1, 1], P("a"), P("b"), P("c")))
    assert thirds["sizes"] == [0.3334, 0.3333, 0.3333]                 # sums to 1
    assert sum(thirds["sizes"]) == pytest.approx(1.0, abs=1e-12)
    odd = A.canonical_node(h([0.123456, 0.876544], P("a"), P("b")))
    assert odd["sizes"] == [0.1235, 0.8765]
    assert A.canonical_node({"tabs": ["a", "b"], "current": "x"})["current"] == "a"


def test_signature_ignores_who_shared_and_unknown_keys_but_not_sizes():
    t = _tree(h([0.3, 0.7], P("a"), P("b")))
    sig = A.signature(t)
    assert A.signature({**t, "shared_by": "LABOR-1", "shared_at": "2026-12-16T14:03:12Z",
                        "legends": {"a": [0.1, 0.2]}}) == sig
    assert A.signature(_tree(h([0.31, 0.69], P("a"), P("b")))) != sig
    assert len(sig) == 64 and A.signature(json.loads(json.dumps(t))) == sig


# -- validation ------------------------------------------------------------------------

def test_validation_accepts_a_good_tree_and_names_each_fault():
    good = _tree(h([0.4, 0.6], P("a"), {"tabs": ["b", "c"], "current": "c"}),
                 groups={"g": {"areas": {"top": {"size": 1.0, "node": P("d")}}}})
    assert A.check(good) == "" and A.valid(good)
    assert A.check({**good, "format": 2}) == "newer"
    assert A.check({**good, "format": "1"}) != ""
    assert A.check([]) != ""
    bad = {
        "unknown node": _tree(h([0.5, 0.5], P("a"), {"grid": []})),
        "twice": _tree(h([0.5, 0.5], P("a"), P("a"))),
        "twice across a group": _tree(P("a"), groups={"g": {"areas": {
            "top": {"size": 1.0, "node": P("a")}}}}),
        "nan": _tree(h([math.nan, 1.0], P("a"), P("b"))),
        "inf": _tree(h([math.inf, 1.0], P("a"), P("b"))),
        "negative": _tree(h([-0.1, 1.1], P("a"), P("b"))),
        "sizes mismatch": _tree(h([1.0], P("a"), P("b"))),
        "unknown area": {"format": 1, "areas": {"centre": {"size": 1, "node": P("a")}}},
        "long id": _tree(P("x" * 129)),
        "split h/v": _tree({"split": "x", "sizes": [1], "items": [P("a")]}),
        "area size": {"format": 1, "areas": {"top": {"size": -1, "node": P("a")}}},
    }
    for why, tree in bad.items():
        assert A.check(tree) not in ("", "newer"), why
    assert A.check(_tree(P("x" * 128))) == ""
    many = _tree(h([1.0] * 513, *[P(f"p{i}") for i in range(513)]))
    assert "512" in A.check(many)
    assert A.check(_tree(h([1.0] * 512, *[P(f"p{i}") for i in range(512)]))) == ""
    node = P("leaf")
    for _ in range(24):
        node = h([1.0, 1.0], node, P(f"x{_}")) if _ % 2 else v([1.0, 1.0], node, P(f"x{_}"))
    assert "24" in A.check(_tree(node))


# -- fitting: prune and place extras -----------------------------------------------------

def test_prune_renormalises_collapses_and_merges():
    t = _tree(h([0.2, 0.3, 0.5], P("a"), P("b"), P("c")))
    assert A.fit(t, rows("a", "c"))["areas"]["top"]["node"] == h([0.2857, 0.7143],
                                                                 P("a"), P("c"))
    t = _tree(v([0.4, 0.6], P("a"), h([0.5, 0.5], P("b"), P("c"))))
    assert A.fit(t, rows("b", "c"))["areas"]["top"]["node"] == h([0.5, 0.5], P("b"), P("c"))
    t = _tree(h([0.5, 0.5], P("a"), v([0.5, 0.5], P("b"), h([0.5, 0.5], P("c"), P("d")))))
    assert A.fit(t, rows("a", "c", "d"))["areas"]["top"]["node"] == h(
        [0.5, 0.25, 0.25], P("a"), P("c"), P("d"))                    # same direction merged
    t = _tree(h([0.5, 0.5], P("a"), {"tabs": ["b", "c", "d"], "current": "c"}))
    assert A.fit(t, rows("a", "b", "d"))["areas"]["top"]["node"]["items"][1] == {
        "tabs": ["b", "d"], "current": "b"}
    assert A.fit(t, rows("a", "d"))["areas"]["top"]["node"]["items"][1] == P("d")
    assert A.fit(_tree(P("gone")), [])["areas"] == {}


def test_place_extras_against_hand_computed_fractions():
    assert A.fit(None, rows("a", "b", "c", "d"))["areas"] == {"top": {"size": 1.0, "node":
        h([0.25, 0.25, 0.25, 0.25], P("a"), P("b"), P("c"), P("d"))}}
    t = _tree(h([0.6, 0.4], P("a"), P("b")))
    one = A.fit(t, rows("a", "b", "c"))["areas"]["top"]["node"]
    assert one == h([0.45, 0.3, 0.25], P("a"), P("b"), P("c"))        # min(1/3, 1/4)
    two = A.fit(t, rows("a", "b", "c", "d"))["areas"]["top"]["node"]
    assert two == h([0.3375, 0.225, 0.1875, 0.25], P("a"), P("b"), P("c"), P("d"))
    t = _tree(h([0.5, 0.5], P("a"), P("b")))
    assert A.fit(t, rows("a", "b", "c"))["areas"]["top"]["node"]["sizes"] == [0.375, 0.375,
                                                                             0.25]
    t = _tree(v([0.5, 0.5], P("a"), P("b")))                             # a v root is wrapped
    assert A.fit(t, rows("a", "b", "c"))["areas"]["top"]["node"] == h(
        [0.75, 0.25], v([0.5, 0.5], P("a"), P("b")), P("c"))
    t = {"format": 1, "areas": {"left": {"size": 1.0, "node": P("a")}}, "groups": {}}
    got = A.fit(t, rows("a", "b"))["areas"]
    assert got["top"] == {"size": 0.3, "node": P("b")} and got["left"]["node"] == P("a")


def test_place_extras_is_the_same_one_at_a_time_or_at_once():
    t = _tree(h([0.7, 0.3], P("a"), P("b")))
    step = A.fit(A.fit(t, rows("a", "b", "c")), rows("a", "b", "c", "d"))
    assert step == A.fit(t, rows("a", "b", "c", "d"))
    assert A.fit(step, rows("a", "b", "c", "d")) == step                 # idempotent


def test_a_grouped_panel_goes_to_its_group_and_moves_with_place_in():
    layout = [("g", "group", None), ("a", "numeric", None),
              ("x", "chart", "g"), ("y", "chart", "g")]
    fresh = A.fit(None, layout)
    assert fresh["areas"]["top"]["node"] == h([0.5, 0.5], P("g"), P("a"))
    assert fresh["groups"]["g"]["areas"]["top"]["node"] == h([0.5, 0.5], P("x"), P("y"))
    t = _tree(h([0.6, 0.4], P("g"), P("a")), groups={"g": {"areas": {"top": {
        "size": 1.0, "node": h([0.25, 0.75], P("x"), P("y"))}}}})
    moved = A.fit(t, [("g", "group", None), ("x", "chart", "g"), ("y", "chart", "g"),
                      ("a", "numeric", "g")])                         # Place in ▸ g
    assert moved["areas"]["top"]["node"] == P("g")
    assert moved["groups"]["g"]["areas"]["top"]["node"] == h(
        [0.1875, 0.5625, 0.25], P("x"), P("y"), P("a"))
    out = A.fit(t, [("g", "group", None), ("a", "numeric", None), ("x", "chart", None),
                    ("y", "chart", "g")])                             # x back out
    assert out["groups"]["g"]["areas"]["top"]["node"] == P("y")
    assert out["areas"]["top"]["node"] == h([0.45, 0.3, 0.25], P("g"), P("a"), P("x"))


def test_fits_needs_half_the_remembered_panels_with_their_kinds():
    t = _tree(h([0.25] * 4, P("a"), P("b"), P("c"), P("d")))
    kinds = {"a": "chart", "b": "chart", "c": "numeric", "d": "numeric"}
    assert A.fits(t, kinds, [("a", "chart", None), ("b", "chart", None)])
    assert not A.fits(t, kinds, [("a", "chart", None)])
    assert not A.fits(t, kinds, [("a", "numeric", None), ("b", "numeric", None),
                                 ("c", "chart", None)])                # re-created
    assert A.fits(t, {}, [("a", "numeric", None), ("b", "x", None)])  # kinds unknown


# -- cells -----------------------------------------------------------------------------

def test_alloc_gives_leftover_pixels_to_the_largest_remainders():
    assert A.alloc(1000, [0.25, 0.75], 1, 6) == [249, 745]            # 248.5 / 745.5
    assert A.alloc(100, [1, 1, 1], 0, 6) == [34, 33, 33]
    assert A.alloc(101, [0.5, 0.5], 1, 6) == [48, 47]                 # 47.5 each
    assert sum(A.alloc(997, [0.1234, 0.5432, 0.3334], 2, 6)) == 997 - 12
    assert A.alloc(10, [0.5, 0.5], 3, 6) == [0, 0]                    # no room


def test_cells_and_area_rects_against_hand_computed_pixels():
    scope = {"areas": {"top": {"size": 0.2, "node": h([0.5, 0.5], P("t1"), P("t2"))},
                       "bottom": {"size": 0.1, "node": P("b")},
                       "left": {"size": 0.3, "node": P("l")},
                       "right": {"size": 0.7, "node": v([0.4, 0.6], P("r1"), {
                           "tabs": ["r2", "r3"], "current": "r3"})}}}
    # rows top/mid/bottom share 500 - 2*6 = 488 px as .2/.7/.1: 97.6/341.6/48.8
    assert A.area_rects(scope["areas"], 1000, 500, 6) == {
        "top": (1000, 98), "bottom": (1000, 49), "left": (298, 341), "right": (696, 341)}
    assert A.cells(scope, 1000, 500, 6) == {
        "t1": (497, 98), "t2": (497, 98), "b": (1000, 49), "l": (298, 341),
        "r1": (696, 134), "r3": (696, 201)}                           # the front tab carries


# -- diff, errors and edits ---------------------------------------------------------------

def test_diff_tolerance_structure_tab_order_and_front_tab():
    base = _tree(h([0.5, 0.5], P("a"), {"tabs": ["b", "c"], "current": "b"}))
    near = _tree(h([0.5049, 0.4951], P("a"), {"tabs": ["b", "c"], "current": "c"}))
    far = _tree(h([0.5051, 0.4949], P("a"), {"tabs": ["b", "c"], "current": "b"}))
    assert A.diff(base, near) == []                                   # 0.49 pp, front tab
    assert [k for _w, k, _p in A.diff(base, far)] == ["proportion"]   # 0.51 pp
    swapped = _tree(h([0.5, 0.5], P("a"), {"tabs": ["c", "b"], "current": "b"}))
    assert [k for _w, k, _p in A.diff(base, swapped)] == ["tab order"]
    other = _tree(v([0.5, 0.5], P("a"), {"tabs": ["b", "c"], "current": "b"}))
    assert [k for _w, k, _p in A.diff(base, other)] == ["structure"]
    assert A.max_error(base, near) == pytest.approx(0.49)
    assert A.max_error(base, near, front=True) == math.inf
    assert A.max_error(base, other) == math.inf


def test_a_split_edit_changes_that_split_only():
    t = _tree(h([0.35, 0.65], v([0.6, 0.4], P("a"), P("b")),
                v([0.55, 0.45], P("c"), h([0.6, 0.4], P("d"), P("e")))))
    before = json.loads(json.dumps(t))
    assert A.set_split_sizes(t, "", "h", [["a", "b"], ["c", "d", "e"]], [0.4, 0.6])
    assert t["areas"]["top"]["node"]["sizes"] == [0.4, 0.6]
    errs = {w: pp for w, k, pp in A.errors(before, t) if k == "proportion"}
    assert errs["top"] == pytest.approx(5.0)
    assert all(pp == 0 for w, pp in errs.items() if w != "top")
    assert not A.set_split_sizes(t, "", "h", [["a"], ["b"]], [0.5, 0.5])   # no such split
    assert A.set_tabs(_tree({"tabs": ["x", "y"], "current": "x"}), "", ["y", "x"], "y")
    t2 = _tree({"tabs": ["x", "y"], "current": "x"})
    assert A.set_current(t2, "", "y") and A.fronts(t2) == {"x": "y"}
    assert A.with_fronts(_tree({"tabs": ["x", "y"], "current": "x"}),
                         {"x": "y"})["areas"]["top"]["node"]["current"] == "y"
    assert A.with_fronts(t2, {"x": "nope"})["areas"]["top"]["node"]["current"] == "y"


def test_merge_structure_replaces_the_smallest_changed_subtree_only():
    intent = _tree(h([0.3, 0.7], P("a"), v([0.6, 0.4], P("b"), P("c"))))
    measured = _tree(h([0.5, 0.5], P("a"), v([0.5, 0.5], P("c"), P("b"))))
    assert A.merge_structure(intent, measured)
    assert intent["areas"]["top"]["node"] == h([0.3, 0.7], P("a"), v([0.5, 0.5], P("c"),
                                                                        P("b")))
    same = _tree(h([0.3, 0.7], P("a"), v([0.6, 0.4], P("b"), P("c"))))
    assert not A.merge_structure(same, _tree(h([0.9, 0.1], P("a"), v([0.1, 0.9], P("b"),
                                                                       P("c")))))
    assert same["areas"]["top"]["node"]["sizes"] == [0.3, 0.7]        # fractions kept
    tabbed = _tree(h([0.3, 0.7], P("a"), v([0.6, 0.4], P("b"), P("c"))))
    assert A.merge_structure(tabbed, _tree(h([0.4, 0.6], P("a"), {"tabs": ["b", "c"],
                                                                  "current": "c"})))
    assert tabbed["areas"]["top"]["node"] == h([0.3, 0.7], P("a"), {"tabs": ["b", "c"],
                                                                     "current": "c"})
    areas = _tree(h([0.5, 0.5], P("a"), P("b")))
    measured = {"format": 1, "groups": {}, "areas": {
        "top": {"size": 0.6, "node": P("a")}, "bottom": {"size": 0.4, "node": P("b")}}}
    assert A.merge_structure(areas, measured)
    assert areas["areas"] == {"top": {"size": 0.6, "node": P("a")},
                              "bottom": {"size": 0.4, "node": P("b")}}
    g = _tree(P("g"), groups={"g": {"areas": {"top": {"size": 1.0, "node": h(
        [0.25, 0.75], P("x"), P("y"))}}}})
    m = {"format": 1, "areas": {}, "groups": {"g": {"areas": {"top": {"size": 1.0,
         "node": v([0.5, 0.5], P("x"), P("y"))}}}}}
    assert A.merge_structure(g, m, "g")
    assert g["groups"]["g"]["areas"]["top"]["node"] == v([0.5, 0.5], P("x"), P("y"))
    assert g["areas"]["top"]["node"] == P("g")


# -- the per-machine store -------------------------------------------------------------

def test_store_round_trip_working_sig_and_unknown_keys(tmp_path):
    path = A.ArrangementStore.path_for(str(tmp_path), "h1/../x y")
    assert os.path.dirname(path) == os.path.join(str(tmp_path), "arrangements")
    assert os.path.basename(path) == "h1_.._x_y.json"
    s = A.ArrangementStore.load(path)
    assert s.writable and s.local("Main") is None and s.working_sig is None
    assert not s.save() and not os.path.exists(path)                  # nothing to write
    t = _tree(h([0.3, 0.7], P("a"), {"tabs": ["b", "c"], "current": "c"}))
    s.set_local("Main", t, {"a": "chart", "b": "numeric", "c": "gauge"})
    s.set_local(A.UNBOUND, _tree(P("z")), {"z": "chart"})
    s.note_working("Main", A.blob_signature("AAAA"))
    assert s.save() and not s.save()
    raw = json.load(open(path, encoding="utf-8"))
    raw["from_a_later_build"] = {"keep": True}
    raw["layouts"]["Main"]["view"] = {"chart-2": [0, 1]}
    json.dump(raw, open(path, "w", encoding="utf-8"))
    s2 = A.ArrangementStore.load(path)
    assert s2.local("Main") == A.canonical(t) and s2.kinds("Main")["c"] == "gauge"
    assert s2.local(A.UNBOUND) == A.canonical(_tree(P("z")))
    assert s2.working_key == "Main" and s2.working_sig == A.blob_signature("AAAA")
    s2.note_working(A.UNBOUND, A.blob_signature("BBBB"))
    s2.save()
    raw = json.load(open(path, encoding="utf-8"))
    assert raw["from_a_later_build"] == {"keep": True}               # kept
    assert raw["layouts"]["Main"]["view"] == {"chart-2": [0, 1]}
    assert A.ArrangementStore.load(path).working_key is A.UNBOUND


def test_store_front_tabs_and_an_invalid_local(tmp_path):
    s = A.ArrangementStore(str(tmp_path / "s.json"))
    t = _tree(h([0.5, 0.5], P("a"), {"tabs": ["b", "c"], "current": "b"}))
    s.set_local("L", t, {})
    s.set_front("L", "b", "c")
    assert s.local("L")["areas"]["top"]["node"]["items"][1]["current"] == "c"
    s.set_local("L", t, {})                                           # local carries it now
    assert "front" not in s.data["layouts"]["L"]
    s.data["layouts"]["bad"] = {"local": {"format": 1, "areas": {"top": {"size": 1,
                                                                          "node": {}}}}}
    assert s.local("bad") is None
    s.data["layouts"]["later"] = {"local": {"format": 2, "areas": {}}}
    assert s.local("later") is None


def test_a_damaged_store_is_kept_aside_and_a_newer_one_left_alone(tmp_path):
    path = str(tmp_path / "arrangements" / "p.json")
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    s = A.ArrangementStore.load(path)
    aside = [n for n in os.listdir(os.path.dirname(path)) if n.startswith("p.json.corrupt-")]
    assert len(aside) == 1 and s.writable and s.local("x") is None
    assert open(os.path.join(os.path.dirname(path), aside[0])).read() == "{not json"
    newer = json.dumps({"format": 2, "layouts": {"x": {"local": "?"}}})
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(newer)
    s = A.ArrangementStore.load(path)
    assert not s.writable and s.local("x") is None
    s.set_local("x", _tree(P("a")), {})
    assert not s.save() and open(path).read() == newer                # never written
    os.remove(path)
    os.makedirs(path)                                                 # unreadable (a lock)
    s = A.ArrangementStore.load(path)
    assert not s.writable


# -- the blob decoder ------------------------------------------------------------------

def _golden():
    with open(GOLDEN, encoding="utf-8") as fh:
        return json.load(fh)["cases"]


@pytest.mark.parametrize("name", [n for n in _golden() if "expect" in _golden()[n]])
def test_the_decoder_reads_qt_blobs_as_qt_lays_them_out(name):
    case = _golden()[name]
    tree, floating = A.tree_from_session(case["session"])
    panels = [(p["id"], p["kind"], p.get("group")) for p in case["session"]["layout"]["panels"]]
    got = A.fit(tree, panels)
    assert got == case["expect"]
    assert A.check(got) == "" and floating == []
    if "raw_leaves" in case:                     # a removed panel's placeholder is in the
        scope, _ = A.decode_state(case["session"]["dock"]["workspace"])   # blob, pruned
        assert sorted(A.scope_leaves(scope)) == sorted(case["raw_leaves"])
        assert set(A.tree_leaves(got)) < set(case["raw_leaves"])


def test_the_decoder_places_a_dock_saved_floating_where_it_sat():
    case = _golden()["generated: a dock saved floating"]
    scope, floating = A.decode_state(case["session"]["dock"]["workspace"])
    assert floating == case["floating"] == ["numeric-2"]
    assert scope == case["expect_scope"]
    assert A.leaves(scope["areas"]["top"]["node"]) == ["numeric-1", "numeric-2", "numeric-3"]


def test_the_decoder_refuses_what_it_does_not_understand():
    blob = _golden()["generated: nested splits, a tab stack, a group"]["session"]["dock"][
        "workspace"]
    import base64
    raw = base64.b64decode(blob)
    for bad in ("not base64!", base64.b64encode(raw[:7]).decode(),
                base64.b64encode(b"\x00\x00\x00\xfe" + raw[4:]).decode(),
                base64.b64encode(raw[:8] + b"\xfc" + raw[9:]).decode(),
                base64.b64encode(raw[:9] + b"\x00\x00\x00\x09" + raw[13:]).decode()):
        with pytest.raises(A.BlobError):
            A.decode_state(bad)
    for cut in range(len(raw)):                  # truncated anywhere: a BlobError or a
        try:                                     # tree, never another exception
            A.decode_state(base64.b64encode(raw[:cut]).decode())
        except A.BlobError:
            pass
    for i in range(len(raw)):                    # any byte flipped: the same
        flipped = raw[:i] + bytes([raw[i] ^ 0xFF]) + raw[i + 1:]
        try:
            A.decode_state(base64.b64encode(flipped).decode())
        except A.BlobError:
            pass
    with pytest.raises(A.BlobError):
        A.tree_from_session({"dock": {"workspace": "AAAA"}, "layout": {"panels": []}})
    assert A.tree_from_session({"layout": {}})[0] == A.empty_tree()
    assert A.blob_signature(blob) == A.blob_signature(str(blob))
    assert A.blob_signature(None) is None and A.blob_signature("") is None


@pytest.mark.parametrize("session", [
    {"dock": "x"}, {"dock": [1, 2]}, {"dock": 5}, {"dock": None},
    {"layout": {"panels": 5}}, {"layout": [1]}, {"layout": "x"},
    {"layout": {"panels": [5, "x", {"kind": "group", "id": "g", "state": "x"},
                           {"kind": "group", "id": 7, "state": {"dock": "AAAA"}}]}},
    "not an object", None, [1, 2]])
def test_a_hand_edited_file_of_the_wrong_types_holds_no_arrangement(session):
    """Valid JSON with a value of the wrong type (a hand edit, a foreign tool; the
    layout's own import reports it) is no blob, never a TypeError or an
    AttributeError out of an open: 1.4.2 contained both."""
    assert A.tree_from_session(session) == (A.empty_tree(), [])
    assert isinstance(A.file_signature(session), str)


def test_the_file_signature_follows_the_blobs_only():
    blob = _golden()["generated: nested splits, a tab stack, a group"]["session"]
    sig = A.file_signature(blob)
    other = json.loads(json.dumps(blob))
    other["devices"] = [{"driver": "sim"}]
    other["dock"]["geometry"] = "AAAA"
    other["layout"]["panels"][0]["title"] = "renamed"
    assert A.file_signature(other) == sig                 # not devices, window, content
    other["dock"]["workspace"] = other["dock"]["workspace"][:-4] + "AAAA"
    assert A.file_signature(other) != sig
    group = json.loads(json.dumps(blob))
    g = next(p for p in group["layout"]["panels"] if p["kind"] == "group")
    g["state"]["dock"] = "AAAA"
    assert A.file_signature(group) != sig                 # a group's blob is part of it


def test_store_keeps_a_replaced_arrangement_and_the_files_blobs(tmp_path):
    """`before` keeps the arrangement a newer one replaced (nothing is lost; 14c offers
    it back); `file_sig` remembers a layout file's blobs. Both survive set_local and a
    reload. A `front` that is not an object is ignored."""
    path = str(tmp_path / "s.json")
    s = A.ArrangementStore(path)
    mine = _tree(h([0.3, 0.7], P("a"), P("b")))
    assert not s.keep_before("Main", "file changed")       # nothing to keep
    s.set_local("Main", mine, {"a": "chart", "b": "chart"})
    s.note_file("Main", "f1")
    assert s.keep_before("Main", "file changed")
    s.set_local("Main", _tree(h([0.6, 0.4], P("a"), P("b"))), {})
    assert s.save()
    s2 = A.ArrangementStore.load(path)
    assert s2.before("Main") == {"tree": A.canonical(mine), "why": "file changed"}
    assert s2.file_sig("Main") == "f1" and s2.file_sig("Other") is None
    s2.data["layouts"]["Main"]["front"] = ["not", "an", "object"]
    assert s2.local("Main") is not None
    s2.data["layouts"]["Main"]["before"] = {"tree": "?", "why": "x"}
    assert s2.before("Main") is None


def test_a_store_that_could_not_be_read_says_so(tmp_path):
    path = str(tmp_path / "p.json")
    os.makedirs(path)                                     # unreadable (a lock)
    s = A.ArrangementStore.load(path)
    assert s.read_failed and not s.writable
    os.rmdir(path)
    s = A.ArrangementStore.load(path)
    assert not s.read_failed and s.writable
