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
                        "from_a_later_version": {"a": [0.1, 0.2]}}) == sig
    assert A.signature(_tree(h([0.31, 0.69], P("a"), P("b")))) != sig
    assert len(sig) == 64 and A.signature(json.loads(json.dumps(t))) == sig
    # a legend dragged aside is part of the arrangement (PR 15): it signs; a tree
    # without one keeps the signature it had before legends existed
    assert A.signature({**t, "legends": {"a": [0.1, 0.2]}}) != sig
    assert A.signature({**t, "legends": {}}) == sig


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


# -- the shared arrangement (PR 14b): stamps, effective_shared, writes, the store ------

def _key(tree, by="LABOR-1", at="2026-12-16T14:03:12Z"):
    return {**A.canonical(tree), "shared_by": by, "shared_at": at}


def _rec(tree, frm="key", by="LABOR-1", at="2026-12-16T14:03:12Z", kinds=None, **kw):
    rec = {"shared": A.canonical(tree), "from": frm, "kinds": kinds or {}}
    if frm == "key":
        rec.update({"shared_by": by, "shared_at": at,
                    "blobs": {"workspace": "W-" + at, "groups": {}}})
    rec.update(kw)
    return rec


AB = _tree(h([0.3, 0.7], P("a"), P("b")))
AB2 = _tree(h([0.6, 0.4], P("a"), P("b")))
AB3 = _tree(v([0.5, 0.5], P("a"), P("b")))
ROWS = rows("a", "b")


def test_the_stamp_is_lamport_style_and_ties_order_alike_on_every_bench():
    now = A.parse_stamp("2026-12-16T12:00:00Z")
    ahead = "2027-12-16T12:00:00Z"                       # a bench a year ahead
    assert A.stamp([], now=now) == "2026-12-16T12:00:00Z"
    assert A.stamp([ahead, "2025-01-01T00:00:00Z", None, "junk"], now=now) \
        == "2027-12-16T12:00:01Z"                         # later than all it has seen
    assert A.stamp_ahead(ahead, now=now) and not A.stamp_ahead(A.stamp([], now=now), now=now)
    assert A.stamp_text("LABOR-1", "2026-12-16T14:03:12Z") == "LABOR-1 shared on 16 Dec 2026"
    assert A.stamp_text("LABOR-1", "2099-01-01T00:00:00Z") == "LABOR-1 shared"
    a = {"tree": AB, "shared_at": "2026-12-16T14:03:12Z", "shared_by": "B"}
    b = {"tree": AB2, "shared_at": "2026-12-16T14:03:12Z", "shared_by": "A"}
    c = {"tree": AB3, "shared_at": "2026-12-16T14:03:12Z", "shared_by": "B"}
    assert A.order(a) > A.order(b)                        # same second: by bench
    assert (A.order(a) > A.order(c)) == (A.signature(AB) > A.signature(AB3))
    assert A.order({"tree": AB, "shared_at": "2026-12-16T14:03:13Z", "shared_by": "A"}) \
        > A.order(a)


def test_a_file_key_is_valid_newer_invalid_or_none():
    assert A.file_key({"layout": {}}) == ("none", None)
    assert A.file_key(None) == ("none", None)
    assert A.file_key({"arrangement": _key(AB)})[0] == "valid"
    assert A.file_key({"arrangement": {**_key(AB), "format": 2}})[0] == "newer"
    assert A.file_key({"arrangement": {"format": 1, "areas": {"top": {"node": {"x": 1}}}}}
                      )[0] == "invalid"
    legend = {**_key(AB), "legends": {"a": [0.1, 0.2]}}  # PR 15's optional key: kept
    info = A.key_info(legend)
    assert info["tree"]["legends"] == {"a": [0.1, 0.2]} and "shared_at" not in info["tree"]
    assert A.key_of(info) == legend


@pytest.mark.parametrize("file_key,rec,want_rule,want", [
    ("older", "key", "1r", AB2),      # the record's later key is kept (restored later)
    ("equal", "key", 1, AB),
    ("newer", "key", 1, AB3),
    ("missing", "key", 2, AB2),
    ("format2", "key", 2, AB2),
    ("invalid", "key", 2, AB2),
    ("newer", "blob", 1, AB3),
    ("missing", "blob", 2, AB2),
    ("missing", "none", 3, AB),       # no record: the file's blob is decoded
    ("newer", "none", 1, AB3),
])
def test_effective_shared_takes_the_first_rule_that_applies(
        monkeypatch, file_key, rec, want_rule, want):
    keys = {"older": _key(AB, at="2026-12-15T00:00:00Z"),
            "equal": _key(AB, at="2026-12-16T14:03:12Z"),
            "newer": _key(AB3, at="2026-12-17T00:00:00Z"),
            "format2": {**_key(AB3), "format": 2},
            "invalid": {"format": 1, "areas": 5}}
    data = {"layout": {}, "dock": {"workspace": "BLOB"}}
    if file_key in keys:
        data["arrangement"] = keys[file_key]
    record = {"key": _rec(AB2 if file_key != "equal" else AB),
              "blob": _rec(AB2, frm="blob"), "none": None}[rec]
    monkeypatch.setattr(A, "tree_from_session", lambda d: (A.canonical(AB), []))
    got = A.effective_shared(data, record, ROWS)
    assert got["rule"] == want_rule
    assert A.diff(got["tree"], want) == []


def test_effective_shared_fit_check_and_the_later_stamp_cutoff(monkeypatch):
    monkeypatch.setattr(A, "tree_from_session", lambda d: (A.canonical(AB), []))
    old = _rec(AB2, frm="blob", kinds={"a": "chart", "b": "chart"})
    # the layout was deleted and re-created under the same name: other kinds
    assert A.effective_shared({"layout": {}}, old, ROWS)["rule"] == 3
    # nothing to decode: every panel side by side
    monkeypatch.setattr(A, "tree_from_session", lambda d: (A.empty_tree(), []))
    got = A.effective_shared(None, None, ROWS)
    assert got["rule"] == 4 and got["from"] == "none"
    # a key stamped after the open waits for the next open (the catch-up)
    data = {"arrangement": _key(AB3, at="2026-12-17T00:00:00Z")}
    cut = A.parse_stamp("2026-12-16T23:00:00Z")
    assert A.effective_shared(data, _rec(AB2), ROWS, not_after=cut)["rule"] == 2
    # a solo project's file written since by someone else: the record is not trusted
    monkeypatch.setattr(A, "tree_from_session", lambda d: (A.canonical(AB3), []))
    assert A.effective_shared({"layout": {}}, _rec(AB2, frm="blob"), ROWS,
                              trust_record=False)["rule"] == 3


def test_a_restore_writes_only_a_key_this_machine_pinned_with_a_later_stamp():
    later = _rec(AB2, at="2026-12-17T00:00:00Z")
    assert A.restore_for({"layout": {}}, later)["tree"] == A.canonical(AB2)
    assert A.restore_for(None, later) is not None                        # a missing file
    assert A.restore_for({"arrangement": _key(AB, at="2026-12-16T00:00:00Z")}, later)
    assert A.restore_for({"arrangement": _key(AB, at="2026-12-18T00:00:00Z")}, later) is None
    assert A.restore_for({"arrangement": {**_key(AB), "format": 2}}, later) is None
    assert A.restore_for({"arrangement": {"format": 1, "areas": 5}}, later) is None
    assert A.restore_for({"layout": {}}, _rec(AB2, frm="blob")) is None  # never a blob's
    assert A.restore_for({"layout": {}}, {**later, "local": A.canonical(AB3)}
                         )["tree"] == A.canonical(AB2)                    # never `local`


def test_a_content_write_keeps_everything_but_the_content():
    layout_file = {"panels": [{"id": "g", "kind": "group", "title": "G",
                               "state": {"dock": "FILE-G", "later": 1}},
                              {"id": "c", "kind": "chart", "title": "Old", "group": "g"}]}
    data = {"version": 1, "devices": [{"uuid": "theirs"}], "layout": layout_file,
            "dock": {"geometry": "GEO", "window": "WIN", "workspace": "FILE-W"},
            "panel_order": {"x": [1]}, "later_key": {"y": 2},
            "arrangement": {**_key(AB), "format": 2}}
    live = {"panels": [{"id": "g", "kind": "group", "title": "G",
                        "state": {"dock": "LIVE-G", "later": 1}},
                       {"id": "c", "kind": "chart", "title": "New", "group": "g"},
                       {"id": "g2", "kind": "group", "title": "G2",
                        "state": {"dock": "LIVE-G2"}}], "routes": {}}
    out = A.content_write(data, live)
    assert out["layout"]["panels"][1]["title"] == "New"
    assert out["layout"]["panels"][0]["state"] == {"dock": "FILE-G", "later": 1}
    assert out["layout"]["panels"][2]["state"] == {"dock": "LIVE-G2"}    # a new group
    for k in ("devices", "dock", "panel_order", "later_key", "arrangement", "version"):
        assert out[k] == data[k], k
    assert list(out)[-1] == "arrangement"
    rest = _rec(AB2, at="2026-12-17T00:00:00Z")
    rest["blobs"] = {"workspace": "REC-W", "groups": {"g": "REC-G"}}
    out = A.content_write({**data, "arrangement": None}, live, A.info_of(rest))
    assert out["arrangement"]["shared_at"] == "2026-12-17T00:00:00Z"
    assert out["dock"]["workspace"] == "REC-W" and out["dock"]["geometry"] == "GEO"
    assert out["layout"]["panels"][0]["state"]["dock"] == "REC-G"
    new = A.content_write(None, live)                        # a missing file
    assert new["devices"] == [] and "dock" not in new and "arrangement" not in new


def test_a_new_layout_has_no_devices_or_window_and_a_solo_one_keeps_them():
    live = {"panels": [{"id": "a", "kind": "chart", "title": "A"}]}
    old = {"devices": [{"uuid": "x"}], "dock": {"geometry": "G", "window": "W",
                                                "workspace": "OLD", "later": 3},
           "later_key": 1}
    out = A.new_layout_write(old, live, "LIVE", _key(AB))
    assert out["devices"] == [] and out["dock"] == {"workspace": "LIVE", "later": 3}
    assert out["later_key"] == 1 and list(out)[-1] == "arrangement"
    sess = {"version": 1, "devices": [{"uuid": "mine"}], "layout": live,
            "dock": {"geometry": "MG", "window": "MW", "workspace": "MS"}}
    solo = A.solo_write(old, sess, _key(AB2))
    assert solo["devices"] == [{"uuid": "mine"}] and solo["dock"]["geometry"] == "MG"
    assert solo["dock"]["later"] == 3 and solo["later_key"] == 1
    assert A.diff(solo["arrangement"], AB2) == []
    kept = A.solo_write({**old, "arrangement": {**_key(AB), "format": 2}}, sess, _key(AB2))
    assert kept["arrangement"]["format"] == 2                 # a later format: never replaced


def test_store_pin_mine_migration_missing_since_and_rename(tmp_path):
    path = str(tmp_path / "s.json")
    s = A.ArrangementStore(path)
    s.set_local("Main", AB, {"a": "chart", "b": "chart"})    # what 14a wrote
    assert s.migrate("Main") and not s.migrate("Main")
    assert s.local("Main") is None and s.shared_info("Main")["from"] == "blob"
    assert A.diff(s.shown("Main"), AB) == []
    info = {"tree": _key(AB2), "from": "key", "shared_by": "LABOR-1",
            "shared_at": "2026-12-16T14:03:12Z", "blobs": {"workspace": "W"}}
    info["tree"] = {k: v for k, v in info["tree"].items() if k not in ("shared_by",
                                                                       "shared_at")}
    s.pin("Main", info, {"a": "chart", "b": "chart"})
    s.set_mine("Main", AB3, {"a": "chart", "b": "chart"}, A.signature(AB2))
    assert A.diff(s.shown("Main"), AB3) == [] and s.local_base("Main") == A.signature(AB2)
    s.clear_local("Main")
    s.set_fronts("Main", {"a": "b"})
    s.set_before("Main", AB3, "replaced")
    s.save()
    s2 = A.ArrangementStore.load(path)
    assert s2.shared_info("Main")["shared_by"] == "LABOR-1"
    assert s2.record("Main")["front"] == {"a": "b"} and s2.before("Main")["why"] == "replaced"
    s2.data["working_key"] = "Main"
    assert s2.move("Main", "Chamber") and s2.record("Main") is None
    assert s2.working_key == "Chamber"
    s2.set_local("Other", AB, {})
    assert not s2.move("Chamber", "Other")                   # the new name has one
    s2.sweep(["Other"], day="2026-12-20")
    assert s2.record("Chamber")["missing_since"] == "2026-12-20"
    s2.sweep(["Other"], day="2027-01-10")                     # 21 days: still kept
    assert s2.record("Chamber") is not None
    s2.sweep(["Other", "Chamber"], day="2027-01-10")          # back: found again
    assert "missing_since" not in s2.record("Chamber")
    s2.sweep(["Other"], day="2027-01-10")
    s2.sweep(["Other"], day="2027-02-10")                     # 31 days: dropped
    assert s2.record("Chamber") is None and s2.record("Other") is not None


def test_a_git_remote_makes_a_project_one_with_colleagues(tmp_path):
    import types
    folder = tmp_path / "p"
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
    solo = types.SimpleNamespace(path=str(folder), is_hub=False)
    assert not A.has_colleagues(solo) and not A.has_colleagues(None)
    (folder / ".git" / "config").write_text(
        '[core]\n\tbare = false\n[remote "origin"]\n\turl = https://x.invalid/p.git\n',
        encoding="utf-8")
    assert A.has_colleagues(solo)
    assert A.has_colleagues(types.SimpleNamespace(path=str(tmp_path / "none"), is_hub=True))
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {folder / '.git'}\n", encoding="utf-8")
    assert A.has_git_remote(str(wt))


def test_a_git_config_that_cannot_be_read_keeps_the_projects_last_answer(
        tmp_path, monkeypatch):
    """A lock on .git/config (an antivirus, backup or sync tool on Windows) never
    turns a project with colleagues into a solo one for a write: the folder's last
    answer stands, and with none it counts as shared (the side that never writes
    this bench's window, devices or arrangement into a layout file)."""
    import builtins
    real_open = builtins.open

    def locked(file, *a, **k):
        if os.path.basename(str(file)) == "config":
            raise PermissionError(13, "The process cannot access the file", str(file))
        return real_open(file, *a, **k)
    shared, solo, fresh = tmp_path / "shared", tmp_path / "solo", tmp_path / "fresh"
    for folder, text in ((shared, '[remote "origin"]\n\turl = https://x.invalid/p.git\n'),
                         (solo, "[core]\n\tbare = false\n"),
                         (fresh, "[core]\n\tbare = false\n")):
        (folder / ".git").mkdir(parents=True)
        (folder / ".git" / "config").write_text(text, encoding="utf-8")
    assert A.has_git_remote(str(shared)) and not A.has_git_remote(str(solo))
    monkeypatch.setattr(builtins, "open", locked)
    assert A.has_git_remote(str(shared))
    assert not A.has_git_remote(str(solo))
    assert A.has_git_remote(str(fresh))           # (never read: taken as shared)
    assert not A.has_git_remote(str(tmp_path / "no-git"))
    monkeypatch.setattr(builtins, "open", real_open)
    assert not A.has_git_remote(str(fresh))


def test_a_linked_git_worktree_with_a_remote_has_colleagues(tmp_path):
    """A project folder that is a linked git worktree reads its remotes from the
    main repository's config (its gitdir's ``commondir``)."""
    import subprocess
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@x.invalid"]
    subprocess.run([*git, "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "-C", str(repo), "remote", "add", "origin",
                    "https://hub.invalid/project.git"], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"],
                   check=True)
    subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    assert (wt / ".git").is_file()
    assert A.has_git_remote(str(wt))
    subprocess.run([*git, "-C", str(repo), "remote", "remove", "origin"], check=True)
    assert not A.has_git_remote(str(wt))


def test_a_record_fits_by_the_panels_this_bench_last_saw():
    """Rule 2 tests the record against the layout's panels as this bench last saw
    them (``note_panels``), not against its pinned tree: a layout this bench changed
    panel by panel keeps its record; one with other panels does not."""
    four = _tree(h([0.25] * 4, P("a"), P("b"), P("c"), P("d")))
    store = A.ArrangementStore("unused")
    store.pin("Main", {"tree": four, "from": "blob"}, A.kinds_of(rows("a", "b", "c", "d")))
    now = rows("a", "e", "f", "g")
    assert not A.record_fits(store.record("Main"), now)        # (by its tree: 1 of 4)
    store.note_panels("Main", A.kinds_of(now))
    assert A.record_fits(store.record("Main"), now)
    got = A.effective_shared({"layout": {}}, store.record("Main"), now)
    assert got["rule"] == 2 and A.diff(got["tree"], four) == []
    assert not A.record_fits(store.record("Main"), rows("a", "e", "f", "g", kind="gauge"))
    assert not A.record_fits(store.record("Main"), rows("x", "y"))
    assert A.record_fits({"shared": A.canonical(four)}, rows("a", "b"))   # (no kinds)


def test_after_a_gesture_the_catch_up_adopts_no_key():
    """``not_after`` -inf (the catch-up after an arrangement gesture): no key the file
    holds is adopted, not even one whose stamp cannot be read."""
    rec = _rec(AB2, frm="blob")
    for at in ("2025-01-01T00:00:00Z", "not a stamp"):
        data = {"arrangement": _key(AB3, at=at)}
        assert A.effective_shared(data, rec, ROWS)["rule"] == 1
        assert A.effective_shared(data, rec, ROWS, not_after=-math.inf)["rule"] == 2


def test_the_store_keeps_own_written_and_a_newer_format(tmp_path):
    store = A.ArrangementStore(str(tmp_path / "s.json"))
    store.pin("Main", {"tree": AB, "from": "blob", "own": True}, {})
    assert store.shared_info("Main")["own"] is True
    store.pin("Main", store.shared_info("Main"), {})          # (rule 2: kept)
    assert store.record("Main")["own"] is True
    store.pin("Main", A.key_info(_key(AB3)), {})               # a key: no longer own
    assert "own" not in store.record("Main") and not store.shared_info("Main")["own"]
    assert store.written("Main") is None
    store.note_written("Main", _key(AB2))
    assert store.written("Main") == A.canonical(AB2)
    store.save()
    assert A.ArrangementStore.load(store.path).written("Main") == A.canonical(AB2)
    with open(store.path, "w", encoding="utf-8") as fh:
        json.dump({"format": 99}, fh)
    newer = A.ArrangementStore.load(store.path)
    assert newer.newer and not newer.writable


def test_panel_rows_of_a_layout_dict():
    layout = {"panels": [{"id": "g", "kind": "group"}, {"id": "c", "kind": "chart",
                                                         "group": "g"}, 5, {"kind": "x"}]}
    assert A.panel_rows_of(layout) == [("g", "group", None), ("c", "chart", "g")]
    assert A.panel_rows_of({"panels": 5}) == [] and A.panel_rows_of(None) == []


# -- Share arrangement (DESIGN §8.5.6, PR 14c) -----------------------------------------

def test_a_share_write_changes_only_the_arrangement_and_its_blobs():
    """Share's own writer: ``arrangement``, ``dock.workspace`` and the blob of each
    group the file has; the content (a colleague's newer one too), devices, window
    and unknown keys stay. A group the live dashboard does not have keeps its blob,
    and a group entry without a ``state`` object gets none (that would be content).
    The canonical content is the same."""
    from ferrodac.core.layoutbase import safe_canonical
    data = {"version": 1, "devices": [{"uuid": "theirs"}],
            "layout": {"panels": [{"id": "g", "kind": "group", "title": "Theirs",
                                   "state": {"dock": "FILE-G", "later": 1}},
                                  {"id": "g2", "kind": "group", "title": "G2"},
                                  {"id": "g3", "kind": "group", "title": "G3",
                                   "state": {"dock": "FILE-G3"}}],
                       "later": {"z": 1}},
            "dock": {"geometry": "GEO", "window": "WIN", "workspace": "FILE-W"},
            "panel_order": {"x": [1]}, "later_key": {"y": 2},
            "arrangement": _key(AB)}
    key = _key(AB2, at="2026-12-17T00:00:00Z")
    out = A.share_write(data, key, {"workspace": "LIVE-W",
                                    "groups": {"g": "LIVE-G", "g2": "LIVE-G2"}})
    assert out["arrangement"] == key and list(out)[-1] == "arrangement"
    assert out["dock"] == {"geometry": "GEO", "window": "WIN", "workspace": "LIVE-W"}
    panels = out["layout"]["panels"]
    assert panels[0]["state"] == {"dock": "LIVE-G", "later": 1}
    assert "state" not in panels[1]                       # no state: none added
    assert panels[2]["state"] == {"dock": "FILE-G3"}      # not live here: kept
    assert panels[0]["title"] == "Theirs" and out["layout"]["later"] == {"z": 1}
    for k in ("version", "devices", "panel_order", "later_key"):
        assert out[k] == data[k], k
    assert safe_canonical(out["layout"]) == safe_canonical(data["layout"])
    assert data["dock"]["workspace"] == "FILE-W"           # the input is not changed
    later = A.share_write({**data, "arrangement": {**_key(AB), "format": 2}}, key, {})
    assert later["arrangement"] == key                     # an explicit Share replaces it
    assert later["dock"]["workspace"] == "FILE-W"          # (no live blob: the file's)


def test_a_newer_key_is_one_later_than_the_one_this_machine_pinned():
    pinned = _rec(AB, at="2026-12-16T14:03:12Z")
    assert A.newer_key({"arrangement": _key(AB, at="2026-12-16T14:03:12Z")}, pinned) is None
    assert A.newer_key({"arrangement": _key(AB2, at="2026-12-15T00:00:00Z")}, pinned) is None
    got = A.newer_key({"arrangement": _key(AB2, at="2026-12-17T00:00:00Z"),
                       "dock": {"workspace": "W"}}, pinned)
    assert got["shared_at"] == "2026-12-17T00:00:00Z" and got["blobs"]["workspace"] == "W"
    assert A.newer_key({"arrangement": _key(AB2)}, _rec(AB, frm="blob")) is not None
    assert A.newer_key({"arrangement": _key(AB2)}, None) is not None
    assert A.newer_key({"arrangement": {**_key(AB2), "format": 2}}, pinned) is None
    assert A.newer_key({"layout": {}}, pinned) is None and A.newer_key(None, pinned) is None


def test_the_store_drops_what_it_kept_to_bring_back(tmp_path):
    s = A.ArrangementStore(str(tmp_path / "s.json"))
    assert not s.drop_before("Main")
    s.set_before("Main", AB, "reset")
    s.dirty = False
    assert s.drop_before("Main") and s.dirty and s.before("Main") is None
    assert not s.drop_before("Main")


def test_stamp_parts_name_the_bench_and_the_day():
    assert A.stamp_parts("LABOR-1", "2026-12-16T14:03:12Z") == ("LABOR-1", "16 Dec 2026")
    assert A.stamp_parts("LABOR-1", "2026-12-16T14:03:12Z", year=False) == ("LABOR-1",
                                                                             "16 Dec")
    assert A.stamp_parts(None, "junk") == ("a colleague", "")
    assert A.stamp_parts("X", "2099-01-01T00:00:00Z") == ("X", "")   # ahead of this clock


# -- legends (PR 15, Q-A4: a dragged legend is part of the arrangement) ----------------

def _with_legends(t, **legends):
    return {**t, "legends": dict(legends)}


def test_a_legends_place_is_canonical_clamped_and_rounded():
    t = _tree(h([0.5, 0.5], P("c1"), P("c2")))
    raw = _with_legends(t, c2=[0.123456, 1.2], c1=(-0.5, 0.5),
                        bad=["x", 0.1], nan=[float("nan"), 0.1], short=[0.1])
    assert A.canonical(raw)["legends"] == {"c1": [0.0, 0.5], "c2": [0.1235, 1.0]}
    assert list(A.canonical(raw)["legends"]) == ["c1", "c2"]          # sorted by id
    assert "legends" not in A.canonical(_with_legends(t))             # none: no key
    assert A.valid(_with_legends(t, c1="not a place"))                # never invalid
    assert A.valid({**t, "legends": "not an object"})
    assert "legends" not in A.canonical({**t, "legends": "not an object"})


def test_fit_keeps_the_legends_of_panels_that_have_one():
    t = _with_legends(_tree(h([0.5, 0.25, 0.25], P("c1"), P("n2"), P("c3"))),
                      c1=[0.1, 0.9], n2=[0.5, 0.5], c3=[0.2, 0.2], gone=[0.3, 0.3])
    rs = [("c1", "chart", None), ("n2", "numeric", None), ("c3", "specwf", None)]
    assert A.fit(t, rs)["legends"] == {"c1": [0.1, 0.9], "c3": [0.2, 0.2]}
    assert "legends" not in A.fit(t, [("n2", "numeric", None)])


def test_the_diff_takes_a_legend_more_than_half_a_point_away_or_dragged_in_one_only():
    t = _tree(h([0.5, 0.5], P("c1"), P("c2")))
    a = _with_legends(t, c1=[0.2, 0.3])
    assert A.diff(a, _with_legends(t, c1=[0.2049, 0.3])) == []          # 0.49 point
    assert [k for _w, k, _p in A.diff(a, _with_legends(t, c1=[0.2, 0.3051]))] == ["legend"]
    assert [k for _w, k, _p in A.diff(a, t)] == ["legend"]              # default place
    assert [k for _w, k, _p in A.diff(t, a)] == ["legend"]
    assert A.diff(a, a) == [] and A.max_error(a, t) == 0.0              # (measures splits)


def test_set_legend_moves_one_legend_and_none_puts_it_back():
    t = _tree(h([0.5, 0.5], P("c1"), P("c2")))
    assert A.set_legend(t, "c1", [0.25, 0.75]) and t["legends"] == {"c1": [0.25, 0.75]}
    assert not A.set_legend(t, "c1", [0.25, 0.75])                     # unchanged
    assert A.set_legend(t, "c2", (0.9, 0.1)) and list(t["legends"]) == ["c1", "c2"]
    assert A.set_legend(t, "c1", None) and A.set_legend(t, "c2", None)
    assert "legends" not in t


def test_a_key_with_legends_survives_the_shared_arrangement_paths():
    t = _with_legends(_tree(h([0.5, 0.5], P("c1"), P("c2"))), c1=[0.1, 0.8])
    rs = [("c1", "chart", None), ("c2", "chart", None)]
    key = A.new_key(t, "LABOR-1", "2026-12-16T14:03:12Z")
    assert key["legends"] == {"c1": [0.1, 0.8]} and A.valid(key)
    info = A.effective_shared({"layout": {}, "arrangement": key}, None, rs)
    assert info["rule"] == 1 and A.fit(info["tree"], rs)["legends"] == {"c1": [0.1, 0.8]}
    assert A.key_of(info)["legends"] == {"c1": [0.1, 0.8]}               # written back
    rec = {"shared": info["tree"], "from": "key", "shared_by": "LABOR-1",
           "shared_at": "2026-12-16T14:03:12Z", "kinds": {"c1": "chart", "c2": "chart"}}
    dropped = A.content_write({"layout": {}}, {"panels": []}, A.restore_for({}, rec))
    assert dropped["arrangement"]["legends"] == {"c1": [0.1, 0.8]}       # restored


def test_a_layout_write_puts_the_panel_order_before_the_arrangement():
    key = A.new_key(_tree(P("c1")), "LABOR-1", "2026-12-16T14:03:12Z")
    order = {"bars-1": ["ui/s2", "ui/s1"]}
    old = {"version": 1, "layout": {}, "arrangement": key, "panel_order": {"x": ["a"]},
           "later": 1}
    out = A.content_write(old, {"panels": []}, None, order=order)
    assert out["panel_order"] == order and list(out)[-1] == "arrangement"
    assert out["later"] == 1
    fresh = A.content_write({"version": 1, "layout": {}, "arrangement": key},
                            {"panels": []}, None, order=order)
    assert list(fresh)[-2:] == ["panel_order", "arrangement"]
    assert "panel_order" not in A.content_write(old, {"panels": []}, None, order={})
    assert A.content_write(old, {"panels": []}, None)["panel_order"] == {"x": ["a"]}
    new = A.new_layout_write(None, {"panels": []}, None, key, order=order)
    assert new["panel_order"] == order and list(new)[-1] == "arrangement"
    solo = A.solo_write(None, {"layout": {}, "dock": {}}, key, order=order)
    assert solo["panel_order"] == order and list(solo)[-1] == "arrangement"


def test_the_store_keeps_this_benchs_order_and_view_per_layout(tmp_path):
    path = str(tmp_path / "arrangements" / "p.json")
    store = A.ArrangementStore(path)
    store.note_order("Main", {"bars-1": ("bars", ["ui/s2", "ui/s1"]), "empty": ("chart", [])})
    store.note_view("Main", {"chart-3": ("chart", {"y": [1.0, 2.0], "logy": False})})
    store.note_view(A.UNBOUND, {"wf-4": ("waterfall", {"levels": [0.5, 3.0]})})
    assert store.dirty and store.save()
    again = A.ArrangementStore.load(path)
    assert again.order("Main") == {"bars-1": ("bars", ["ui/s2", "ui/s1"])}
    assert again.view("Main") == {"chart-3": ("chart", {"y": [1.0, 2.0], "logy": False})}
    assert again.view(A.UNBOUND) == {"wf-4": ("waterfall", {"levels": [0.5, 3.0]})}
    assert again.order("Other") == {} and again.view("Other") == {}
    again.note_view("Main", {})                    # every view fits itself again
    assert again.view("Main") == {} and "view" not in again.record("Main")
    assert again.move("Main", "Renamed") and again.order("Renamed")   # follows a rename
    again.data["layouts"]["Renamed"]["order"]["junk"] = ["not", 1]    # a hand edit
    assert "junk" not in again.order("Renamed")


def test_a_tree_decoded_from_a_blob_takes_the_legends_of_the_one_it_is_compared_with():
    """A blob cannot hold a legend's place: a tree decoded from one (an older
    version rewrote it) takes the legends of the arrangement it is compared with or
    replaces, so the legend alone never reads as a rearrangement (§8.5.9)."""
    decoded = _tree(h([0.5, 0.5], P("c1"), P("c2")))
    ref = _with_legends(_tree(h([0.3, 0.7], P("c1"), P("c2"))), c1=[0.1, 0.9])
    out = A.with_legends(decoded, ref)
    assert out["legends"] == {"c1": [0.1, 0.9]}
    assert A.diff(out, ref)[0][1] == "proportion" and len(A.diff(out, ref)) == 1
    assert A.diff(A.with_legends(_tree(h([0.3, 0.7], P("c1"), P("c2"))), ref), ref) == []
    assert "legends" not in A.with_legends(_with_legends(decoded, c2=[0.5, 0.5]), None)
    assert "legends" not in decoded                                     # (a new tree)


def test_the_store_keeps_the_entries_this_bench_last_read_or_wrote(tmp_path):
    path = str(tmp_path / "arrangements" / "p.json")
    store = A.ArrangementStore(path)
    store.note_order_seen("Main", {"bars-1": ("bars", ["ui/s3", "ui/s1"])})
    assert store.dirty and store.save()
    again = A.ArrangementStore.load(path)
    assert again.order_seen("Main") == {"bars-1": ("bars", ["ui/s3", "ui/s1"])}
    assert again.order_seen("Other") == {}
    again.note_order_seen("Main", {})              # the file has none now
    assert again.order_seen("Main") == {} and "order_seen" not in again.record("Main")
