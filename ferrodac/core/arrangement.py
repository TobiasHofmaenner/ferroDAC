"""The panel arrangement as a tree of fractions (DESIGN §8.5.3, §8.5.4).

A layout's *arrangement* is where its panels sit: the workspace's dock areas, the
splits and their ratios, the tab stacks with their order and front tab, and each group
box's inner area. Qt keeps it as a ``saveState()`` pixel blob, which comes back
distorted at any other window size and loses a group's split at every restart. This
module holds it as JSON that has fractions only, so it is the same picture at any
size:

    {"format": 1,
     "areas":  {"top": {"size": 1.0, "node": NODE}, ...},     # top bottom left right
     "groups": {"<group panel id>": {"areas": {...}}},
     "legends": {"<panel id>": [x, y]}}                      # optional (PR 15)

    NODE := {"panel": id}
          | {"tabs": [id, ...], "current": id}
          | {"split": "h" | "v", "sizes": [f, ...], "items": [NODE, ...]}

``"h"`` puts the items side by side. The ``size`` of ``top`` / ``bottom`` is its share
of the height, stacked with the middle row; that of ``left`` / ``right`` its share of
the middle row's width (the workspace has no central widget). ``legends`` gives the
place of each legend the user dragged aside (chart, spectrum, spectrum + waterfall),
as fractions of its plot area: the position of the legend's corner nearest to the
plot's edges (below 0.5: its left or top edge), as pyqtgraph anchors a dragged
legend. A panel with no entry has its legend in the default place.

Pure Python and Qt-free: the model (validation, canonical form, signature), fitting a
tree to a layout's panels (prune, place extras), the pixel cells of a tree at a size,
``diff``, the per-machine store of this bench's arrangements, and a decoder of Qt's
``QMainWindow.saveState()`` blob for the migration of files written before 1.4.3. Only
the app imports it (``ui/arrangement.py`` applies a tree to the widgets); the hub's
import closure does not.
"""

from __future__ import annotations

import base64
import calendar
import copy
import hashlib
import json
import logging
import math
import os
import re
import struct
import time
from collections.abc import Iterable
from typing import Any

from . import panelorder
from .errors import report

log = logging.getLogger("ferrodac.arrangement")

FORMAT = 1
AREAS = ("top", "bottom", "left", "right")
MAX_LEAVES = 512
MAX_DEPTH = 24
MAX_ID = 128
#: the canonical rounding of every fraction (0.01 point)
DECIMALS = 4
#: a difference of at most this many points is "the same arrangement" (diff)
TOLERANCE_PP = 0.5
#: a panel placed by place_extras takes an average column's share, at most this much
EXTRA_SHARE_MAX = 0.25
#: the panel kinds with a legend whose place is part of the arrangement (PR 15)
LEGEND_KINDS = frozenset({"chart", "spectrum", "specwf"})

Tree = dict[str, Any]
Node = dict[str, Any]
# (panel id, kind, group id or None) in layout.panels[] order
PanelRow = tuple[str, str, "str | None"]


def empty_tree() -> Tree:
    return {"format": FORMAT, "areas": {}, "groups": {}}


# --------------------------------------------------------------------------- #
#  nodes
# --------------------------------------------------------------------------- #
def leaves(node: Node) -> list[str]:
    """The panel ids a node places, in reading order (a tab stack's in tab order)."""
    if "panel" in node:
        return [node["panel"]]
    if "tabs" in node:
        return list(node["tabs"])
    return [p for child in node.get("items", ()) for p in leaves(child)]


def first_leaf(node: Node) -> str:
    """The panel that stands for a subtree while it is built: its first leaf."""
    if "panel" in node:
        return node["panel"]
    if "tabs" in node:
        return node["tabs"][0]
    return first_leaf(node["items"][0])


def scope_leaves(scope: dict) -> list[str]:
    """Every panel id placed in a scope (``{"areas": ...}``: the workspace or a group)."""
    return [p for a in (scope.get("areas") or {}).values() for p in leaves(a["node"])]


def tree_leaves(tree: Tree) -> list[str]:
    """Every panel id a tree places, the workspace's and every group's."""
    out = scope_leaves(tree)
    for g in (tree.get("groups") or {}).values():
        out += scope_leaves(g)
    return out


def _round_shares(shares: list[float]) -> list[float]:
    """``shares`` normalised to a sum of 1 and rounded to DECIMALS, the rounding
    remainder given to the largest so the rounded values still sum to exactly 1."""
    vals = [s if (isinstance(s, (int, float)) and math.isfinite(s) and s > 0) else 0.0
            for s in shares]
    tot = sum(vals)
    if tot <= 0:
        vals, tot = [1.0] * len(vals), float(len(vals))
    out = [round(v / tot, DECIMALS) for v in vals]
    rest = round(1.0 - sum(out), DECIMALS)
    if rest:
        i = max(range(len(out)), key=lambda k: out[k])
        out[i] = round(out[i] + rest, DECIMALS)
    return out


def canonical_node(node: Node) -> "Node | None":
    """The canonical form of a node: n-ary splits, no split directly inside a split of
    the same direction, every split with at least two items, sizes summing to 1 and
    rounded to DECIMALS. Empty subtrees are dropped (None)."""
    if "panel" in node:
        return {"panel": node["panel"]}
    if "tabs" in node:
        tabs = list(node["tabs"])
        if not tabs:
            return None
        if len(tabs) == 1:
            return {"panel": tabs[0]}
        cur = node.get("current")
        return {"tabs": tabs, "current": cur if cur in tabs else tabs[0]}
    direction = node["split"]
    items: list[Node] = []
    sizes: list[float] = []
    raw = _round_shares(list(node.get("sizes") or [1.0] * len(node["items"])))
    for child, share in zip(node["items"], raw, strict=False):
        c = canonical_node(child)
        if c is None:
            continue
        if c.get("split") == direction:          # merge same-direction nesting
            items += c["items"]
            sizes += [share * s for s in c["sizes"]]
        else:
            items.append(c)
            sizes.append(share)
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    return {"split": direction, "sizes": _round_shares(sizes), "items": items}


def _canonical_scope(scope: dict) -> dict:
    areas = {}
    for name in AREAS:
        a = (scope.get("areas") or {}).get(name)
        if a is None:
            continue
        node = canonical_node(a["node"])
        if node is not None:
            size = a.get("size", 1.0)
            ok = isinstance(size, (int, float)) and math.isfinite(size) and size >= 0
            areas[name] = {"size": round(float(size), DECIMALS) if ok else 1.0,
                           "node": node}
    return {"areas": areas}


def legend_value(value: Any) -> "list | None":
    """A legend's place ``[x, y]`` in canonical form (each a fraction of the plot
    area, clamped to 0..1 and rounded to DECIMALS), or None when ``value`` is not
    two finite numbers."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) for v in value):
        return None
    return [round(min(1.0, max(0.0, float(v))), DECIMALS) for v in value]


def legends_of(tree: Any) -> dict:
    """{panel id: [x, y]} of a tree's ``legends`` in canonical form, sorted by id;
    an entry that is not a short id with two finite numbers is left out (the key is
    optional in format 1, and a malformed one never makes a tree invalid)."""
    found = tree.get("legends") if isinstance(tree, dict) else None
    raw: dict = found if isinstance(found, dict) else {}
    out = {}
    for pid in sorted(k for k in raw if isinstance(k, str) and k and len(k) <= MAX_ID):
        v = legend_value(raw[pid])
        if v is not None:
            out[pid] = v
    return out


def canonical(tree: Tree) -> Tree:
    """The canonical ``{format, areas, groups}`` of a tree (plus ``legends`` when a
    legend was dragged aside): two captures of the same picture give the same JSON.
    Other keys (``shared_by``, a later format's) are not part of it."""
    groups = {}
    for gid in sorted(tree.get("groups") or {}):
        g = _canonical_scope(tree["groups"][gid])
        if g["areas"]:
            groups[gid] = g
    out = {"format": FORMAT, **_canonical_scope(tree), "groups": groups}
    legends = legends_of(tree)
    if legends:
        out["legends"] = legends
    return out


def with_legends(tree: Tree, ref: Any) -> Tree:
    """``tree`` (decoded from a session's blobs, which cannot express a legend's
    place) with the legends of ``ref``, the arrangement it is compared with or
    replaces: an older version that rewrote the blob did not move a legend, so the
    legend stays where ``ref`` has it (DESIGN §8.5.9). A new canonical tree; ``ref``
    None or without legends: none."""
    out = canonical(tree)
    out.pop("legends", None)
    legends = legends_of(ref)
    if legends:
        out["legends"] = legends
    return out


def set_legend(tree: Tree, pid: str, place: Any) -> bool:
    """Put the legend of panel ``pid`` at ``place`` ([x, y]; None: its default
    place) in ``tree``, in place. True when it changed."""
    legends = legends_of(tree)
    v = legend_value(place) if place is not None else None
    if legends.get(pid) == v:
        return False
    if v is None:
        legends.pop(pid, None)
    else:
        legends[pid] = v
    if legends:
        tree["legends"] = {k: legends[k] for k in sorted(legends)}
    else:
        tree.pop("legends", None)
    return True


def signature(tree: Tree) -> str:
    """SHA-256 of the canonical ``{format, areas, groups}`` (and ``legends``, when a
    tree has one: a tree without legends keeps the signature it had before)."""
    blob = json.dumps(canonical(tree), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
#  validation
# --------------------------------------------------------------------------- #
def check(tree: Any) -> str:
    """"" when ``tree`` is a valid format-1 arrangement; "newer" when it is of a later
    format (needs a newer ferroDAC); else why it is invalid. Neither kind is applied."""
    if not isinstance(tree, dict):
        return "not an object"
    fmt = tree.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, int):
        return "no format"
    if fmt > FORMAT:
        return "newer"
    if fmt < 1:
        return f"format {fmt}"
    seen: set[str] = set()
    count = [0]
    why = _check_scope(tree, seen, count)
    if why:
        return why
    groups = tree.get("groups", {})
    if not isinstance(groups, dict):
        return "groups is not an object"
    for gid, g in groups.items():
        if not isinstance(gid, str) or not gid or len(gid) > MAX_ID:
            return "a group id is not a short string"
        if not isinstance(g, dict):
            return f"group {gid!r} is not an object"
        why = _check_scope(g, seen, count)
        if why:
            return f"group {gid!r}: {why}"
    return ""


def _finite_share(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def _check_scope(scope: dict, seen: set, count: list) -> str:
    areas = scope.get("areas", {})
    if not isinstance(areas, dict):
        return "areas is not an object"
    if len(areas) > len(AREAS):
        return "more than 4 areas"
    for name, a in areas.items():
        if name not in AREAS:
            return f"unknown area {name!r}"
        if not isinstance(a, dict) or not _finite_share(a.get("size", 1.0)):
            return f"area {name!r} has no valid size"
        why = _check_node(a.get("node"), seen, count, 1)
        if why:
            return why
    return ""


def _check_id(pid: Any, seen: set, count: list) -> str:
    if not isinstance(pid, str) or not pid:
        return "a panel id is not a string"
    if len(pid) > MAX_ID:
        return "a panel id is longer than 128 characters"
    if pid in seen:
        return f"panel {pid!r} is placed twice"
    seen.add(pid)
    count[0] += 1
    if count[0] > MAX_LEAVES:
        return "more than 512 panels"
    return ""


def _check_node(node: Any, seen: set, count: list, depth: int) -> str:
    if depth > MAX_DEPTH:
        return "nested deeper than 24"
    if not isinstance(node, dict):
        return "a node is not an object"
    if "panel" in node:
        return _check_id(node["panel"], seen, count)
    if "tabs" in node:
        tabs = node["tabs"]
        if not isinstance(tabs, list) or not tabs:
            return "a tab stack has no tabs"
        for pid in tabs:
            why = _check_id(pid, seen, count)
            if why:
                return why
        return ""
    if "split" in node:
        if node["split"] not in ("h", "v"):
            return "a split is neither h nor v"
        items, sizes = node.get("items"), node.get("sizes")
        if not isinstance(items, list) or not items:
            return "a split has no items"
        if not isinstance(sizes, list) or len(sizes) != len(items):
            return "a split's sizes do not match its items"
        if not all(_finite_share(s) for s in sizes):
            return "a size is not finite or is negative"
        for child in items:
            why = _check_node(child, seen, count, depth + 1)
            if why:
                return why
        return ""
    return "unknown node type"


def valid(tree: Any) -> bool:
    return check(tree) == ""


# --------------------------------------------------------------------------- #
#  fitting a tree to the layout's panels: prune and place extras
# --------------------------------------------------------------------------- #
def prune_node(node: Node, have: set) -> "Node | None":
    """``node`` without the panels not in ``have``: siblings renormalised, a split
    left with one child collapsed, same-direction nesting merged (canonical)."""
    if "panel" in node:
        return {"panel": node["panel"]} if node["panel"] in have else None
    if "tabs" in node:
        tabs = [p for p in node["tabs"] if p in have]
        if not tabs:
            return None
        cur = node.get("current")
        return canonical_node({"tabs": tabs, "current": cur})
    items, sizes = [], []
    for child, share in zip(node["items"], node["sizes"], strict=False):
        c = prune_node(child, have)
        if c is not None:
            items.append(c)
            sizes.append(share)
    if not items:
        return None
    return canonical_node({"split": node["split"], "sizes": sizes, "items": items})


def _prune_scope(scope: dict, have: set) -> dict:
    areas = {}
    for name, a in (scope.get("areas") or {}).items():
        if name not in AREAS:
            continue
        node = prune_node(a["node"], have)
        if node is not None:
            areas[name] = {"size": a.get("size", 1.0), "node": node}
    return {"areas": areas}


def _place_extras(scope: dict, extras: list[str]) -> None:
    """Panels the scope does not place become new columns at the right of its top
    area, in order. In an empty scope they share the top area evenly (1.4.2's
    side-by-side default); otherwise each takes an average column's share, at most
    a quarter, and the columns already there shrink to make room. 1.4.2's
    addDockWidget(Top) puts a new panel in the same place."""
    if not extras:
        return
    areas = scope.setdefault("areas", {})
    if not areas:
        n = len(extras)
        node = ({"panel": extras[0]} if n == 1 else
                {"split": "h", "sizes": _round_shares([1.0] * n),
                 "items": [{"panel": p} for p in extras]})
        areas["top"] = {"size": 1.0, "node": node}
        return
    top = areas.get("top")
    if top is None:                              # other areas only: a new top row
        areas["top"] = top = {"size": 0.3, "node": {"panel": extras[0]}}
        extras = extras[1:]
    root = top["node"]
    kids = list(root["items"]) if root.get("split") == "h" else [root]
    sizes = list(root["sizes"]) if root.get("split") == "h" else [1.0]
    for pid in extras:
        share = min(1.0 / (len(kids) + 1), EXTRA_SHARE_MAX)
        sizes = [s * (1.0 - share) for s in sizes] + [share]
        kids.append({"panel": pid})
    top["node"] = (canonical_node({"split": "h", "sizes": sizes, "items": kids})
                   or {"panel": extras[-1]})


def fit(tree: "Tree | None", panels: Iterable[PanelRow]) -> Tree:
    """``tree`` fitted to a layout's panels: a panel the layout no longer holds (or
    that moved into or out of a group) is pruned, and a panel the tree does not
    place goes to the right of its scope's top area (_place_extras), in
    ``layout.panels[]`` order. Deterministic: every bench places the same unplaced
    panel the same way. A legend's place is kept while its panel is in the layout.
    Returns a new canonical tree; keys other than format, areas, groups and legends
    are not carried."""
    rows = list(panels)
    tree = tree if isinstance(tree, dict) else {}
    top_ids = [pid for pid, _kind, group in rows if not group]
    group_ids = [pid for pid, kind, group in rows if kind == "group" and not group]
    out = {"format": FORMAT, **_prune_scope(tree, set(top_ids)), "groups": {}}
    placed = set(scope_leaves(out))
    _place_extras(out, [p for p in top_ids if p not in placed])
    for gid in group_ids:
        members = [pid for pid, _kind, group in rows if group == gid]
        if not members:
            continue
        g = _prune_scope((tree.get("groups") or {}).get(gid) or {}, set(members))
        placed = set(scope_leaves(g))
        _place_extras(g, [p for p in members if p not in placed])
        out["groups"][gid] = g
    kinds = kinds_of(rows)
    legends = {pid: v for pid, v in legends_of(tree).items()
               if kinds.get(pid) in LEGEND_KINDS}
    if legends:
        out["legends"] = legends
    return canonical(out)


def kinds_of(panels: Iterable[PanelRow]) -> dict[str, str]:
    return {pid: kind for pid, kind, _group in panels}


def record_fits(rec: "dict | None", panels: Iterable[PanelRow]) -> bool:
    """Rule 2's test (DESIGN §8.5.4): whether this machine's record of a layout
    still fits it. At least half of the panels the record remembers — ``kinds``, the
    layout's panels as this bench last saw them (refreshed at each open and each
    write of working.json while the layout is open here, ``note_panels``) — are
    still in it, each with the same kind. A layout this bench changed a lot itself,
    panel by panel, keeps fitting; one deleted and re-created under the same name by
    someone else does not. A record without kinds: its shared tree's leaves."""
    if not isinstance(rec, dict):
        return False
    rows = list(panels)
    kinds = rec.get("kinds")
    if isinstance(kinds, dict) and kinds:
        have = kinds_of(rows)
        same = sum(1 for pid, kind in kinds.items()
                   if pid in have and (kind is None or kind == have[pid]))
        return 2 * same >= len(kinds)
    shared = rec.get("shared")
    return fits(shared if isinstance(shared, dict) else {}, None, rows)


def fits(tree: Tree, kinds: "dict | None", panels: Iterable[PanelRow]) -> bool:
    """Whether a remembered tree still fits a layout: at least half of its leaves
    are still in it, each with the same kind (when the kinds were remembered). A
    layout deleted and re-created under the same name by someone else does not."""
    known = tree_leaves(tree)
    if not known:
        return True
    have = kinds_of(panels)
    kinds = kinds if isinstance(kinds, dict) else {}
    same = sum(1 for pid in known
               if pid in have and (pid not in kinds or kinds[pid] == have[pid]))
    return 2 * same >= len(known)


# --------------------------------------------------------------------------- #
#  cells: the pixels of a tree at a size
# --------------------------------------------------------------------------- #
def alloc(total: int, fracs: list[float], n_sep: int, sep: int) -> list[int]:
    """Split ``total - n_sep * sep`` pixels by ``fracs``; the leftover pixels go to
    the largest remainders (ties: the earlier item)."""
    avail = max(0, int(total) - n_sep * sep)
    tot = sum(fracs) or 1.0
    raw = [f / tot * avail for f in fracs]
    out = [int(math.floor(x)) for x in raw]
    rest = avail - sum(out)
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - out[i]), i))
    for i in order[:max(0, rest)]:
        out[i] += 1
    return out


def node_cells(node: Node, w: int, h: int, sep: int, out: dict) -> None:
    """Each visible cell's (w, h), keyed by the panel that carries it: a tab stack's
    current tab (its cell includes the tab bar)."""
    if "panel" in node:
        out[node["panel"]] = (w, h)
    elif "tabs" in node:
        out[node.get("current") or node["tabs"][0]] = (w, h)
    else:
        n = len(node["items"])
        if node["split"] == "h":
            for child, cw in zip(node["items"], alloc(w, node["sizes"], n - 1, sep),
                                 strict=False):
                node_cells(child, cw, h, sep, out)
        else:
            for child, ch in zip(node["items"], alloc(h, node["sizes"], n - 1, sep),
                                 strict=False):
                node_cells(child, w, ch, sep, out)


def area_rects(areas: dict, width: int, height: int, sep: int) -> dict:
    """(w, h) of each present area of a scope ``width`` x ``height``: top and bottom
    span the full width (the default corners), left and right share the middle row."""
    rows = (["top"] if "top" in areas else [])
    has_mid = "left" in areas or "right" in areas
    rows += ["mid"] if has_mid else []
    rows += ["bottom"] if "bottom" in areas else []
    if not rows:
        return {}
    shares = []
    for r in rows:
        if r == "mid":
            used = sum(areas[a]["size"] for a in ("top", "bottom") if a in areas)
            shares.append(max(0.0, 1.0 - used))
        else:
            shares.append(areas[r]["size"])
    if sum(shares) <= 0:
        shares = [1.0] * len(rows)
    hs = alloc(height, shares, len(rows) - 1, sep)
    out = {r: (width, hh) for r, hh in zip(rows, hs, strict=True) if r != "mid"}
    if has_mid:
        mh = hs[rows.index("mid")]
        cols = [a for a in ("left", "right") if a in areas]
        fr = [areas[a]["size"] for a in cols]
        if sum(fr) <= 0:
            fr = [1.0] * len(cols)
        for a, ww in zip(cols, alloc(width, fr, len(cols) - 1, sep), strict=True):
            out[a] = (ww, mh)
    return out


def cells(scope: dict, width: int, height: int, sep: int) -> dict:
    """Every visible cell of a scope at ``width`` x ``height`` with separators of
    ``sep`` pixels: {carrying panel id: (w, h)}."""
    out: dict = {}
    areas = scope.get("areas") or {}
    for name, (w, h) in area_rects(areas, width, height, sep).items():
        node_cells(areas[name]["node"], w, h, sep, out)
    return out


# --------------------------------------------------------------------------- #
#  comparison
# --------------------------------------------------------------------------- #
def _node_errors(want: Node, got: Node, path: str, out: list) -> None:
    if "split" in want:
        if got.get("split") != want["split"]:
            out.append((path, "structure", None))
            return
        wk = [frozenset(leaves(c)) for c in want["items"]]
        gk = [frozenset(leaves(c)) for c in got["items"]]
        if wk != gk:
            out.append((path, "structure", None))
            return
        pp = max(100.0 * abs(a - b) for a, b in zip(want["sizes"], got["sizes"], strict=False))
        out.append((path, "proportion", pp))
        for i, (a, b) in enumerate(zip(want["items"], got["items"], strict=False)):
            _node_errors(a, b, f"{path}/{want['split']}{i}", out)
    elif "tabs" in want:
        if got.get("tabs") != want["tabs"]:
            out.append((path, "tab order" if set(got.get("tabs") or ()) == set(want["tabs"])
                        else "structure", None))
        elif got.get("current") != want.get("current"):
            out.append((path, "front tab", None))
    elif got.get("panel") != want.get("panel"):
        out.append((path, "structure", None))


def _scope_errors(want: dict, got: dict, scope: str, out: list) -> None:
    wa, ga = want.get("areas") or {}, got.get("areas") or {}
    if set(wa) != set(ga):
        out.append((scope, "structure", None))
        return
    for name in wa:
        _node_errors(wa[name]["node"], ga[name]["node"], f"{scope}{name}", out)
        if len(wa) > 1:
            out.append((f"{scope}{name}", "area",
                        100.0 * abs(wa[name]["size"] - ga[name]["size"])))


def errors(want: Tree, got: Tree) -> list:
    """[(where, kind, points)] for every split of ``want`` measured in ``got``: kind
    "proportion" or "area" with the largest difference in points, or "structure",
    "tab order", "front tab" (points None)."""
    out: list = []
    _scope_errors(want, got, "", out)
    wg, gg = want.get("groups") or {}, got.get("groups") or {}
    for gid in sorted(set(wg) | set(gg)):
        _scope_errors(wg.get(gid) or {}, gg.get(gid) or {}, f"{gid}:", out)
    return out


def max_error(want: Tree, got: Tree, *, front: bool = False) -> float:
    """The largest split difference in points; infinite when the structure or the
    tab order differs (``front``: or a front tab)."""
    worst = 0.0
    for _where, kind, pp in errors(want, got):
        if kind in ("proportion", "area"):
            worst = max(worst, pp)
        elif kind != "front tab" or front:
            return math.inf
    return worst


def diff(a: Tree, b: Tree, tol_pp: float = TOLERANCE_PP) -> list:
    """What makes ``b`` a different arrangement from ``a`` ([] when it is the same):
    a structure or tab-order difference, a split more than ``tol_pp`` points off, or
    a legend dragged aside in one and not the other, or more than ``tol_pp`` points
    of its plot apart. Which tab is in front is ignored."""
    out = [(where, kind, pp) for where, kind, pp in errors(canonical(a), canonical(b))
           if kind in ("structure", "tab order")
           or (kind in ("proportion", "area") and pp > tol_pp)]
    la, lb = legends_of(a), legends_of(b)
    for pid in sorted(set(la) | set(lb)):
        if pid not in la or pid not in lb:
            out.append((f"legend {pid}", "legend", None))
            continue
        pp = 100.0 * max(abs(x - y) for x, y in zip(la[pid], lb[pid], strict=True))
        if pp > tol_pp:
            out.append((f"legend {pid}", "legend", pp))
    return out


# --------------------------------------------------------------------------- #
#  editing the intent (gestures)
# --------------------------------------------------------------------------- #
def _scope_of(tree: Tree, scope: str) -> "dict | None":
    if not scope:
        return tree
    return (tree.get("groups") or {}).get(scope)


def find_split(node: Node, direction: str, members: frozenset) -> "Node | None":
    """The split of ``direction`` whose leaves are exactly ``members``, or None."""
    if "split" not in node:
        return None
    if node["split"] == direction and frozenset(leaves(node)) == members:
        return node
    for child in node["items"]:
        hit = find_split(child, direction, members)
        if hit is not None:
            return hit
    return None


def set_split_sizes(tree: Tree, scope: str, direction: str, children: list,
                    sizes: list[float]) -> bool:
    """Give the split of ``scope`` (its children's leaf sets ``children``, in order)
    the fractions ``sizes``; every other split keeps its own. False when the tree has
    no such split."""
    sc = _scope_of(tree, scope)
    if sc is None:
        return False
    members = frozenset(p for c in children for p in c)
    for a in (sc.get("areas") or {}).values():
        node = find_split(a["node"], direction, members)
        if node is None:
            continue
        if [frozenset(leaves(c)) for c in node["items"]] != [frozenset(c) for c in children]:
            return False
        node["sizes"] = _round_shares(sizes)
        return True
    return False


def set_area_sizes(tree: Tree, scope: str, sizes: dict) -> bool:
    sc = _scope_of(tree, scope)
    if sc is None or set(sc.get("areas") or {}) != set(sizes):
        return False
    for name, s in sizes.items():
        sc["areas"][name]["size"] = round(float(s), DECIMALS)
    return True


def set_tabs(tree: Tree, scope: str, order: list[str], current: "str | None") -> bool:
    """The tab stack of ``scope`` holding exactly ``order``'s panels takes that order
    and front tab. False when there is none."""
    sc = _scope_of(tree, scope)
    if sc is None:
        return False
    want = set(order)

    def walk(node):
        if "tabs" in node and set(node["tabs"]) == want:
            node["tabs"] = list(order)
            if current in want:
                node["current"] = current
            return True
        return any(walk(c) for c in node.get("items", ()))
    return any(walk(a["node"]) for a in (sc.get("areas") or {}).values())


def set_current(tree: Tree, scope: str, pid: str) -> bool:
    """The tab stack holding ``pid`` shows it in front. False when it is in none."""
    sc = _scope_of(tree, scope)
    if sc is None:
        return False

    def walk(node):
        if "tabs" in node and pid in node["tabs"]:
            node["current"] = pid
            return True
        return any(walk(c) for c in node.get("items", ()))
    return any(walk(a["node"]) for a in (sc.get("areas") or {}).values())


def fronts(tree: Tree) -> dict[str, str]:
    """{first panel of each tab stack: its front tab}, every scope's."""
    out: dict[str, str] = {}

    def walk(node):
        if "tabs" in node:
            out[node["tabs"][0]] = node.get("current") or node["tabs"][0]
        for c in node.get("items", ()):
            walk(c)
    for sc in [tree] + list((tree.get("groups") or {}).values()):
        for a in (sc.get("areas") or {}).values():
            walk(a["node"])
    return out


def with_fronts(tree: Tree, front: "dict | None") -> Tree:
    """``tree`` with the remembered front tab of each stack (keyed by the stack's
    first panel, as ``fronts`` gives) where it still names a tab of that stack."""
    if not front or not isinstance(front, dict):
        return tree
    out = copy.deepcopy(tree)

    def walk(node):
        if "tabs" in node:
            cur = front.get(node["tabs"][0])
            if cur in node["tabs"]:
                node["current"] = cur
        for c in node.get("items", ()):
            walk(c)
    for sc in [out] + list((out.get("groups") or {}).values()):
        for a in (sc.get("areas") or {}).values():
            walk(a["node"])
    return out


def _same_shape(a: Node, b: Node) -> bool:
    """Same structure (and tab order), whatever the fractions and front tabs."""
    if "panel" in a or "panel" in b:
        return a.get("panel") == b.get("panel")
    if "tabs" in a or "tabs" in b:
        return a.get("tabs") == b.get("tabs")
    return (a["split"] == b["split"] and len(a["items"]) == len(b["items"])
            and all(_same_shape(x, y) for x, y in zip(a["items"], b["items"], strict=False)))


def _merge_node(intent: Node, measured: Node) -> Node:
    if _same_shape(intent, measured):
        return intent
    if ("split" in intent and "split" in measured
            and intent["split"] == measured["split"]
            and [frozenset(leaves(c)) for c in intent["items"]]
            == [frozenset(leaves(c)) for c in measured["items"]]):
        return {"split": intent["split"], "sizes": list(intent["sizes"]),
                "items": [_merge_node(a, b)
                          for a, b in zip(intent["items"], measured["items"],
                                          strict=False)]}
    return copy.deepcopy(measured)


def merge_structure(intent: Tree, measured: Tree, scope: str = "") -> bool:
    """Take into ``intent`` (in place) the structure of ``measured`` for ``scope``:
    the smallest subtree whose structure changed is replaced by its measured form,
    and every fraction outside it is kept. An area whose panels changed is taken
    whole, with the measured area sizes when the set of areas changed. True when
    anything changed."""
    si = _scope_of(intent, scope)
    sm = measured if not scope else (measured.get("groups") or {}).get(scope)
    if si is None or sm is None:
        return False
    ia, ma = si.get("areas") or {}, sm.get("areas") or {}
    new: dict = {}
    for name, m in ma.items():
        i = ia.get(name)
        if i is not None and set(leaves(i["node"])) == set(leaves(m["node"])):
            node = _merge_node(i["node"], m["node"])
        else:
            node = copy.deepcopy(m["node"])
        size = i["size"] if (i is not None and set(ia) == set(ma)) else m["size"]
        new[name] = {"size": size, "node": node}
    before = json.dumps(ia, sort_keys=True)
    si["areas"] = _canonical_scope({"areas": new})["areas"]
    return json.dumps(si["areas"], sort_keys=True) != before


# --------------------------------------------------------------------------- #
#  Qt's saveState() blob → the tree (migration of 1.4.2 files; no widgets)
# --------------------------------------------------------------------------- #
class BlobError(ValueError):
    """A dock-state blob this decoder does not understand: the caller restores it
    the 1.4.2 way and captures the result instead."""


_VERSION_MARKER = 0xFF
_DOCK_STATE = 0xFD
_SEQUENCE, _TABBED, _WIDGET = 0xFC, 0xFA, 0xFB
_POSITIONS = {0: "left", 1: "right", 2: "top", 3: "bottom"}
_MAX_ITEMS = 4096
_MAX_NEST = 64


class _Reader:
    def __init__(self, raw: bytes):
        self.raw, self.at = raw, 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.at + n > len(self.raw):
            raise BlobError("the dock state ends early")
        out = self.raw[self.at:self.at + n]
        self.at += n
        return out

    def u8(self) -> int:
        return self.take(1)[0]

    def i32(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def qstring(self) -> str:
        n = struct.unpack(">I", self.take(4))[0]
        if n == 0xFFFFFFFF:
            return ""
        if n % 2 or n > 4096:
            raise BlobError("a dock name is not a short UTF-16 string")
        try:
            return self.take(n).decode("utf-16-be")
        except UnicodeDecodeError as exc:
            raise BlobError("a dock name is not UTF-16") from exc


def _dock_id(name: str) -> str:
    return name[len("panel::"):] if name.startswith("panel::") else name


def _read_info(r: _Reader, depth: int, floating: list) -> tuple["Node | None", int]:
    """One QDockAreaLayoutInfo → (node or None, its extent if known)."""
    if depth > _MAX_NEST:
        raise BlobError("the dock state is nested too deeply")
    marker = r.u8()
    if marker not in (_SEQUENCE, _TABBED):
        raise BlobError(f"unknown dock marker {marker:#x}")
    tabbed = marker == _TABBED
    current = r.i32() if tabbed else -1
    orient = r.u8()
    if orient not in (1, 2):
        raise BlobError(f"unknown orientation {orient}")
    count = r.i32()
    if not 0 <= count <= _MAX_ITEMS:
        raise BlobError("an inconsistent item count")
    kids: list[tuple[Node, "int | None"]] = []
    names: list["str | None"] = []
    for _ in range(count):
        m = r.u8()
        if m == _WIDGET:
            name = r.qstring()
            flags = r.u8()
            _a, size, _c, _d = r.i32(), r.i32(), r.i32(), r.i32()
            pid = _dock_id(name)
            visible, is_floating = bool(flags & 1), bool(flags & 2)
            names.append(pid if visible else None)
            if not visible or not pid:
                continue
            if is_floating:                    # docked again where it sat (1.4.2's
                floating.append(pid)           # redock_floating), with an average share
                kids.append(({"panel": pid}, None))
            else:
                kids.append(({"panel": pid}, size if size > 0 else None))
        elif m == _SEQUENCE:
            _pos, size, _mn, _mx = r.i32(), r.i32(), r.i32(), r.i32()
            sub, _ext = _read_info(r, depth + 1, floating)
            names.append(None)
            if sub is not None:
                kids.append((sub, size if size > 0 else None))
        else:
            raise BlobError(f"unknown item marker {m:#x}")
    if tabbed:
        tabs = [n["panel"] for n, _s in kids if "panel" in n]
        if not tabs:
            return None, 0
        cur = names[current] if 0 <= current < len(names) else None
        node = canonical_node({"tabs": tabs, "current": cur if cur in tabs else tabs[0]})
        return node, 0
    if not kids:
        return None, 0
    known = [s for _n, s in kids if s]
    avg = (sum(known) / len(known)) if known else 1.0
    node = canonical_node({"split": "h" if orient == 1 else "v",
                           "sizes": [float(s) if s else avg for _n, s in kids],
                           "items": [n for n, _s in kids]})
    return node, int(sum(s or avg for _n, s in kids))


def decode_state(b64: str) -> tuple[dict, list[str]]:
    """``({"areas": ...}, floating ids)`` from a base64 ``QMainWindow.saveState()``
    blob (QMainWindowLayout version marker 0xFF, dock state 0xFD; sequence, tab and
    widget markers 0xFC, 0xFA, 0xFB). Docks are named ``panel::<id>``. A dock saved
    floating (before docks stopped floating) is placed where it sat, with an average
    share, and listed. Raises BlobError on anything unexpected, an unknown marker
    or an inconsistent count."""
    try:
        raw = base64.b64decode(str(b64).encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise BlobError("not base64") from exc
    r = _Reader(raw)
    if r.i32() != _VERSION_MARKER:
        raise BlobError("not a QMainWindow state")
    r.i32()                                     # the caller's version (0)
    if r.u8() != _DOCK_STATE:
        raise BlobError("no dock state")
    count = r.i32()
    if not 0 <= count <= 4:
        raise BlobError("an inconsistent area count")
    floating: list[str] = []
    found: dict = {}
    for _ in range(count):
        pos = r.i32()
        w, h = r.i32(), r.i32()
        name = _POSITIONS.get(pos)
        if name is None or name in found:
            raise BlobError(f"unknown dock area {pos}")
        node, _ext = _read_info(r, 1, floating)
        if node is not None:
            found[name] = (node, max(0, w), max(0, h))
    vert = sum(found[a][2] for a in ("top", "bottom") if a in found)
    mid = [found[a][2] for a in ("left", "right") if a in found]
    vert += max(mid) if mid else 0
    horiz = sum(found[a][1] for a in ("left", "right") if a in found)
    areas = {}
    for name in AREAS:
        if name not in found:
            continue
        node, w, h = found[name]
        tot, part = (vert, h) if name in ("top", "bottom") else (horiz, w)
        areas[name] = {"size": round(part / tot, DECIMALS) if tot > 0 else 1.0,
                       "node": node}
    return {"areas": areas}, floating


def _session_blobs(data: Any) -> tuple["str | None", dict]:
    """The arrangement blobs a session or layout file holds: its ``dock.workspace``
    and ``{group id: state.dock}`` of each group panel. Anything of another type
    than the app writes (a hand edit, a foreign tool: ``"dock": "x"``,
    ``"layout": {"panels": 5}``) counts as no blob; never raises."""
    if not isinstance(data, dict):
        return None, {}
    dock = data.get("dock")
    blob = dock.get("workspace") if isinstance(dock, dict) else None
    groups: dict = {}
    layout = data.get("layout")
    panels = layout.get("panels") if isinstance(layout, dict) else None
    for p in panels if isinstance(panels, list) else ():
        if not isinstance(p, dict) or p.get("kind") != "group":
            continue
        st = p.get("state")
        gblob = st.get("dock") if isinstance(st, dict) else None
        if gblob and isinstance(p.get("id"), str):
            groups[p["id"]] = gblob
    return (blob or None), groups


def tree_from_session(data: Any) -> tuple[Tree, list[str]]:
    """The arrangement a session or layout file written before 1.4.3 holds: its
    ``dock.workspace`` blob and each group panel's ``state.dock``, as a tree (not yet
    fitted: a 1.4.2 blob keeps a placeholder for every panel ever removed from its
    area, which ``fit`` prunes). Also the ids of docks saved floating. A value of
    the wrong type counts as no blob (``_session_blobs``). Raises BlobError when a
    blob cannot be decoded."""
    tree = empty_tree()
    floating: list[str] = []
    blob, groups = _session_blobs(data)
    if blob:
        scope, fl = decode_state(blob)
        tree["areas"] = scope["areas"]
        floating += fl
    for gid, gblob in groups.items():
        scope, fl = decode_state(gblob)
        tree["groups"][gid] = scope
        floating += fl
    return tree, floating


def file_signature(data: Any) -> str:
    """SHA-256 of the arrangement blobs of a layout file (``dock.workspace`` and each
    group's ``state.dock``, as written): what tells a file this bench last wrote or
    loaded from one written since by someone else (another bench, 1.4.2, a copy).
    Device lists, the window and the layout's content are not part of it."""
    blob, groups = _session_blobs(data)
    raw = json.dumps({"workspace": blob if isinstance(blob, str) else repr(blob),
                      "groups": {g: b if isinstance(b, str) else repr(b)
                                 for g, b in groups.items()}},
                     sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def blob_signature(blob: "str | None") -> "str | None":
    """SHA-256 of a ``dock.workspace`` blob as written (None for none)."""
    if not isinstance(blob, str) or not blob:
        return None
    return hashlib.sha256(blob.encode("ascii", "replace")).hexdigest()


# --------------------------------------------------------------------------- #
#  the per-machine store of this bench's arrangements (§8.5.4)
# --------------------------------------------------------------------------- #
#: the record of a dashboard bound to no layout of the project's layouts/ folder
UNBOUND = None


class ArrangementStore:
    """This bench's arrangement records for one project, in
    ``<app data dir>/arrangements/<project id>.json``: outside every project folder,
    so no git sees it and no older version writes it.

    ``{"format": 1, "working_sig": ..., "working_key": ...,
       "layouts": {"<layout stem>": {"local": tree, "kinds": {...}, "front": {...},
                                     "file_sig": ..., "before": {"tree": tree,
                                                                 "why": ...}}},
       "unbound": {"local": tree, "kinds": {...}}}``

    ``local`` is this bench's own arrangement of the layout. ``working_sig`` is the
    SHA-256 of the ``dock.workspace`` blob last written into the project's
    ``working.json`` together with the record ``working_key`` (a layout stem, or
    None for ``unbound``): a restore uses that record only while the blob still is
    the one written with it, so an older version's rearrangement (a rollback) wins.
    ``file_sig`` is the ``file_signature`` of the layout file as this bench last
    wrote or loaded it: File ▸ Open uses ``local`` only while the file still holds
    those blobs. ``before`` keeps a ``local`` that such a newer arrangement replaced
    (``why``: "older version", "file changed"), so nothing is lost; 14c offers it
    back. Since 14b a record also holds the layout's ``shared`` arrangement as this
    machine knows it (``from``, the stamp, ``blobs``; ``own`` for this bench's own,
    pinned at the upgrade), ``local_base``, ``kinds`` (the layout's panels as this
    bench last saw them: rule 2's fit test) and, in a solo project, ``written``
    (the arrangement the file held when this bench last wrote or loaded it).
    Since PR 15 a record also holds this bench's ``view`` of the layout's panels (a
    chart's Y zoom, a waterfall's colour range), the channels' ``order`` of each
    panel as this bench last knew it, and ``order_seen``, the layout file's
    ``panel_order`` entries as this bench last read or wrote them (each per panel
    id, with the panel's kind; core.panelorder).
    Unknown keys, in the file and in each record, are kept. A store of a later
    format is read as empty and never written (``newer``); one that is not JSON is kept aside as
    ``<id>.json.corrupt-<UTC time>`` and started afresh; one that cannot be read (a
    lock) is not written while it cannot be (``read_failed``: the app loads it
    again at its next write)."""

    def __init__(self, path: str, data: "dict | None" = None, *, writable: bool = True):
        self.path = path
        self.data: dict[str, Any] = data if isinstance(data, dict) else {"format": FORMAT}
        self.data.setdefault("format", FORMAT)
        if not isinstance(self.data.get("layouts"), dict):
            self.data["layouts"] = {}
        self.writable = writable
        self.read_failed = False                 # could not be read (a lock): load again
        self.newer = False                       # of a later format: never written
        self.dirty = False
        self.project_id: "str | None" = None     # set by the app: whose store it is,
        self.working_path = ""                   # that project's working.json, and
        self.colleagues = False                  # whether it has colleagues (14b)

    @staticmethod
    def path_for(app_dir: str, project_id: str) -> str:
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(project_id))
        return os.path.join(app_dir, "arrangements", f"{safe or '_'}.json")

    @classmethod
    def load(cls, path: str) -> "ArrangementStore":
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return cls(path)
        except OSError:                          # left alone until it can be read
            report(log, "arrangement store read", key=path)   # (rate-limited: the
            store = cls(path, writable=False)                  # app retries each write)
            store.read_failed = True
            return store
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except ValueError as exc:
            kept = cls._set_aside(path)
            log.warning("arrangement store %s is damaged (%s); %s, starting afresh",
                        path, exc, f"kept as {kept}" if kept else "no copy could be made")
            store = cls(path, writable=bool(kept))
            store.dirty = bool(kept)
            return store
        fmt = data.get("format")
        if not isinstance(fmt, int) or isinstance(fmt, bool) or fmt > FORMAT:
            log.warning("arrangement store %s is of a newer format (%r); it is read as "
                        "empty and not written", path, fmt)
            store = cls(path, writable=False)
            store.newer = True
            return store
        return cls(path, data)

    @staticmethod
    def _set_aside(path: str) -> str:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        dest, n = f"{path}.corrupt-{stamp}", 1
        while os.path.exists(dest):
            n += 1
            dest = f"{path}.corrupt-{stamp}-{n}"
        try:
            os.replace(path, dest)
        except OSError as exc:
            log.warning("could not keep %s aside: %s", path, exc)
            return ""
        return dest

    # -- records ---------------------------------------------------------------
    def _rec(self, key: "str | None", create: bool = False) -> "dict | None":
        if key is UNBOUND:
            rec = self.data.get("unbound")
            if not isinstance(rec, dict):
                if not create:
                    return None
                rec = self.data["unbound"] = {}
            return rec
        layouts = self.data["layouts"]
        rec = layouts.get(key)
        if not isinstance(rec, dict):
            if not create:
                return None
            rec = layouts[key] = {}
        return rec

    def local(self, key: "str | None") -> "Tree | None":
        """This bench's arrangement of a layout (None: none, or not a valid format-1
        tree), with the remembered front tabs."""
        rec = self._rec(key)
        tree = rec.get("local") if rec else None
        if not valid(tree):
            return None
        assert tree is not None and rec is not None
        return with_fronts(copy.deepcopy(tree), rec.get("front"))

    def kinds(self, key: "str | None") -> dict:
        rec = self._rec(key)
        kinds = rec.get("kinds") if rec else None
        return dict(kinds) if isinstance(kinds, dict) else {}

    def before(self, key: "str | None") -> "dict | None":
        """``{"tree": ..., "why": ...}`` a newer arrangement replaced, or None."""
        rec = self._rec(key)
        b = rec.get("before") if rec else None
        return b if isinstance(b, dict) and valid(b.get("tree")) else None

    def keep_before(self, key: "str | None", why: str) -> bool:
        """``local`` is about to be replaced by an arrangement this bench did not make
        (``why``): keep it as ``before`` (the previous ``before`` gives way). True
        when there was one to keep."""
        tree = self.local(key)
        if tree is None:
            return False
        rec = self._rec(key, create=True)
        assert rec is not None
        rec["before"] = {"tree": canonical(tree), "why": why}
        self.dirty = True
        return True

    def file_sig(self, key: "str | None") -> "str | None":
        rec = self._rec(key)
        sig = rec.get("file_sig") if rec else None
        return sig if isinstance(sig, str) else None

    def note_file(self, key: "str | None", sig: str) -> None:
        """The layout file of ``key`` holds the blobs of ``file_signature`` ``sig``,
        as this bench wrote or loaded it."""
        rec = self._rec(key, create=True)
        assert rec is not None
        if rec.get("file_sig") != sig:
            rec["file_sig"] = sig
            self.dirty = True

    def set_local(self, key: "str | None", tree: Tree, kinds: dict) -> None:
        rec = self._rec(key, create=True)
        assert rec is not None
        new = canonical(tree)
        if rec.get("local") != new or rec.get("kinds") != kinds or rec.get("front"):
            rec["local"] = new
            rec["kinds"] = dict(kinds)
            rec.pop("front", None)               # the front tabs are in `local` now
            self.dirty = True

    def set_front(self, key: "str | None", first: str, current: str) -> None:
        """Which tab of the stack starting with ``first`` is in front, while the
        layout has no ``local`` arrangement of this bench."""
        rec = self._rec(key, create=True)
        assert rec is not None
        old = rec.get("front")
        front: dict = old if isinstance(old, dict) else {}
        if front.get(first) != current:
            rec["front"] = {**front, first: current}
            self.dirty = True

    # -- the shared arrangement (14b) ------------------------------------------
    def record(self, key: "str | None") -> "dict | None":
        """The raw record of a layout (or ``UNBOUND``), or None."""
        return self._rec(key)

    def shared_info(self, key: "str | None") -> "dict | None":
        """The layout's shared arrangement as this machine knows it (``info_of``)."""
        return info_of(self._rec(key))

    def local_base(self, key: "str | None") -> "str | None":
        rec = self._rec(key)
        base = rec.get("local_base") if rec else None
        return base if isinstance(base, str) else None

    def migrate(self, key: "str | None") -> bool:
        """The per-field migration of a record 14a wrote (``local`` but no
        ``shared``): ``shared`` is pinned to that tree, ``from: blob``, and ``local``
        becomes null, which changes nothing on screen. True when it ran."""
        rec = self._rec(key)
        if key is UNBOUND or rec is None or valid(rec.get("shared")):
            return False
        mine = rec.get("local")
        if not isinstance(mine, dict) or not valid(mine):
            return False
        rec["shared"] = canonical(mine)
        rec["from"] = "blob"
        rec["local"] = None
        rec.pop("local_base", None)
        self.dirty = True
        return True

    def pin(self, key: str, info: dict, kinds: dict) -> None:
        """``info`` (``effective_shared``'s) becomes the layout's shared arrangement
        on this machine: its tree (as received, for a key), source, stamp and blobs,
        and the kinds of its panels. ``own`` (not from a key): it is this bench's own
        arrangement, pinned at the upgrade, which a Share then does not discard."""
        rec = self._rec(key, create=True)
        assert rec is not None
        frm = info.get("from") if info.get("from") in ("key", "blob", "none") else "blob"
        new = {"shared": copy.deepcopy(info["tree"]) if frm == "key"
               else canonical(info["tree"]), "from": frm}
        if frm == "key":
            new.update({"shared_by": info.get("shared_by"),
                        "shared_at": info.get("shared_at"),
                        "blobs": copy.deepcopy(info.get("blobs") or {})})
        elif info.get("own") is True:            # this bench's own arrangement (the
            new["own"] = True                    # upgrade): kept if a Share replaces it
        leaves_now = set(tree_leaves(info["tree"])) | set(tree_leaves(rec.get("local")
                                                                    or {}))
        had_kinds = rec.get("kinds")
        old_kinds: dict = had_kinds if isinstance(had_kinds, dict) else {}
        new["kinds"] = {pid: kinds.get(pid, old_kinds.get(pid)) for pid in sorted(leaves_now)
                        if kinds.get(pid, old_kinds.get(pid)) is not None}
        changed = any(rec.get(k) != v for k, v in new.items())
        for k in ("shared_by", "shared_at", "blobs", "own"):
            if k not in new and k in rec:
                rec.pop(k)
                changed = True
        if "missing_since" in rec:
            rec.pop("missing_since")
            changed = True
        if changed:
            rec.update(new)
            self.dirty = True

    def set_mine(self, key: "str | None", tree: Tree, kinds: dict, base: "str | None") -> None:
        """This bench's own arrangement of a layout (``local``), made against the
        shared one of signature ``base`` (``local_base``)."""
        rec = self._rec(key, create=True)
        assert rec is not None
        new = canonical(tree)
        if (rec.get("local") != new or rec.get("local_base") != base
                or rec.get("front")):
            rec["local"] = new
            rec["local_base"] = base
            rec.pop("front", None)               # the front tabs are in `local` now
            self.dirty = True
        had = rec.get("kinds")
        old: dict = had if isinstance(had, dict) else {}
        merged = {**old, **{pid: kinds[pid] for pid in tree_leaves(new) if pid in kinds}}
        if merged != old:
            rec["kinds"] = merged
            self.dirty = True

    def note_panels(self, key: str, kinds: dict) -> None:
        """The layout ``key`` holds these panels (``{id: kind}``) as this bench sees
        it now: what rule 2 tests the record against (``record_fits``)."""
        rec = self._rec(key, create=True)
        assert rec is not None
        kinds = {pid: k for pid, k in kinds.items() if isinstance(pid, str)}
        if kinds and rec.get("kinds") != kinds:
            rec["kinds"] = dict(kinds)
            self.dirty = True

    def written(self, key: str) -> "Tree | None":
        """A solo project's layout ``key``: the arrangement its file holds as this
        bench last wrote or loaded it (None: not known yet)."""
        rec = self._rec(key)
        tree = rec.get("written") if rec else None
        return canonical(tree) if isinstance(tree, dict) and valid(tree) else None

    def note_written(self, key: str, tree: Tree) -> None:
        rec = self._rec(key, create=True)
        assert rec is not None
        new = canonical(tree)
        if rec.get("written") != new:
            rec["written"] = new
            self.dirty = True

    # -- this bench's view and channel order of a layout (PR 15) -----------------
    def _per_panel(self, key: "str | None", field: str, value: str) -> dict:
        rec = self._rec(key)
        raw = rec.get(field) if rec else None
        out = {}
        for pid, e in (raw if isinstance(raw, dict) else {}).items():
            if (isinstance(pid, str) and isinstance(e, dict)
                    and isinstance(e.get("kind"), str) and value in e):
                out[pid] = (e["kind"], copy.deepcopy(e[value]))
        return out

    def _note_per_panel(self, key: "str | None", field: str, value: str,
                        items: dict) -> None:
        rec = self._rec(key, create=True)
        assert rec is not None
        new = {pid: {"kind": v[0], value: copy.deepcopy(v[1])}
               for pid, v in sorted((items or {}).items())
               if isinstance(pid, str) and isinstance(v, (tuple, list)) and len(v) == 2
               and isinstance(v[0], str) and v[1]}
        if (rec.get(field) or {}) != new:
            if new:
                rec[field] = new
            else:
                rec.pop(field, None)
            self.dirty = True

    def view(self, key: "str | None") -> dict:
        """{panel id: (kind, view state)} this bench keeps for the layout (a chart's
        Y zoom, a waterfall's colour range; Q-A4): this bench's only, never shared."""
        return self._per_panel(key, "view", "state")

    def note_view(self, key: "str | None", view: dict) -> None:
        """The panels of the layout keep this view on this bench now ({panel id:
        (kind, state)}; a panel with none fits its view itself)."""
        self._note_per_panel(key, "view", "state", view)

    def order(self, key: "str | None") -> dict:
        """{panel id: (kind, keys)}: the channels' order of each panel of the layout
        as this bench last knew it (core.panelorder) — for an import of a file whose
        entry an older bench dropped."""
        return {pid: v for pid, v in self._per_panel(key, "order", "keys").items()
                if isinstance(v[1], list) and all(isinstance(k, str) for k in v[1])}

    def note_order(self, key: "str | None", orders: dict) -> None:
        """The channels' order of each panel whose order this bench knows now
        ({panel id: (kind, keys)})."""
        self._note_per_panel(key, "order", "keys", orders)

    def order_seen(self, key: "str | None") -> dict:
        """{panel id: (kind, keys)}: the layout file's ``panel_order`` entries as
        this bench last read them from it or wrote them into it. A file entry still
        equal to its one here has not changed since, so this bench's ``order`` (which
        may be newer: a re-route waits for a content write) wins over it at an
        import; one that differs is a colleague's newer order."""
        return {pid: v for pid, v in self._per_panel(key, "order_seen", "keys").items()
                if isinstance(v[1], list) and all(isinstance(k, str) for k in v[1])}

    def note_order_seen(self, key: "str | None", entries: dict) -> None:
        """The layout file holds these ``panel_order`` entries ({panel id: (kind,
        keys)}) as this bench just read or wrote it."""
        self._note_per_panel(key, "order_seen", "keys", entries)

    def clear_local(self, key: "str | None") -> None:
        """The layout follows the shared arrangement again on this bench."""
        rec = self._rec(key)
        if rec is not None and (rec.get("local") is not None or "local_base" in rec):
            rec["local"] = None
            rec.pop("local_base", None)
            self.dirty = True

    def set_fronts(self, key: "str | None", front: dict) -> None:
        """Which tab of each stack is in front (keyed by the stack's first panel),
        while the layout follows the shared arrangement on this bench."""
        rec = self._rec(key, create=True)
        assert rec is not None
        front = {k: v for k, v in front.items() if isinstance(k, str) and isinstance(v, str)}
        if (rec.get("front") or {}) != front:
            if front:
                rec["front"] = front
            else:
                rec.pop("front", None)
            self.dirty = True

    def set_before(self, key: "str | None", tree: Tree, why: str) -> None:
        """Keep ``tree`` as the arrangement this bench may want back (``why``:
        "replaced", "reset", "older version", "file changed")."""
        rec = self._rec(key, create=True)
        assert rec is not None
        rec["before"] = {"tree": canonical(tree), "why": why}
        self.dirty = True

    def drop_before(self, key: "str | None") -> bool:
        """Forget the arrangement kept as ``before`` (it was brought back, or this
        bench changed its arrangement since: DESIGN §8.5.4). True when there was
        one."""
        rec = self._rec(key)
        if rec is None or "before" not in rec:
            return False
        rec.pop("before")
        self.dirty = True
        return True

    def shown(self, key: "str | None") -> "Tree | None":
        """What an open of the layout shows on this bench: its ``local`` when it has
        one, else the shared arrangement with this bench's front tabs."""
        rec = self._rec(key)
        if rec is None:
            return None
        if valid(rec.get("local")):
            return canonical(rec["local"])
        if valid(rec.get("shared")):
            return with_fronts(canonical(rec["shared"]), rec.get("front"))
        return None

    def move(self, old: str, new: str) -> bool:
        """A layout was renamed (here, or by a colleague and found by content): its
        record follows when the new name has none. True when it moved."""
        layouts = self.data["layouts"]
        if old == new or not isinstance(layouts.get(old), dict) \
                or isinstance(layouts.get(new), dict):
            return False
        rec = layouts.pop(old)
        rec.pop("missing_since", None)
        layouts[new] = rec
        if self.data.get("working_key") == old:
            self.data["working_key"] = new
        self.dirty = True
        return True

    def sweep(self, stems: Iterable[str], day: "str | None" = None) -> None:
        """Note ``missing_since`` on the record of each layout no longer in the
        project, forget it when the layout is back, and drop a record missing for
        more than MISSING_DAYS days (a layout that comes back meanwhile finds its
        record again)."""
        day = day or today()
        here = set(stems)
        try:
            now = time.mktime(time.strptime(day, "%Y-%m-%d"))
        except ValueError:
            return
        for name in list(self.data["layouts"]):
            rec = self.data["layouts"][name]
            if not isinstance(rec, dict):
                continue
            since = rec.get("missing_since")
            if name in here:
                if since is not None:
                    rec.pop("missing_since")
                    self.dirty = True
                continue
            if not isinstance(since, str):
                rec["missing_since"] = day
                self.dirty = True
                continue
            try:
                then = time.mktime(time.strptime(since, "%Y-%m-%d"))
            except ValueError:
                rec["missing_since"] = day
                self.dirty = True
                continue
            if now - then > MISSING_DAYS * 86400:
                del self.data["layouts"][name]
                self.dirty = True

    @property
    def working_sig(self) -> "str | None":
        sig = self.data.get("working_sig")
        return sig if isinstance(sig, str) else None

    @property
    def working_key(self) -> "str | None":
        key = self.data.get("working_key")
        return key if isinstance(key, str) else UNBOUND

    def note_working(self, key: "str | None", blob_sig: "str | None") -> None:
        """working.json now holds the blob of SHA-256 ``blob_sig``, written with the
        record ``key``."""
        if self.data.get("working_sig") != blob_sig or self.data.get("working_key") != key:
            self.data["working_sig"] = blob_sig
            self.data["working_key"] = key
            self.dirty = True

    def save(self) -> bool:
        """Write the store when it changed (atomic: ``.tmp``, then replace). True when
        it wrote. Raises OSError."""
        if not self.dirty or not self.writable:
            return False
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, self.path)
        self.dirty = False
        return True


# --------------------------------------------------------------------------- #
#  the shared arrangement (PR 14b, DESIGN §8.5.3-§8.5.4)
# --------------------------------------------------------------------------- #
#: the top-level key of a layout file that holds its shared arrangement
KEY = "arrangement"
#: a record whose layout left the project is dropped this many days later
MISSING_DAYS = 30
#: a shared_at further ahead of this bench's clock than this is logged once
AHEAD_S = 86400
_STAMP_FMT = "%Y-%m-%dT%H:%M:%SZ"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
           "Nov", "Dec")
_AHEAD_LOGGED: set = set()
_INVALID_LOGGED: set = set()


def parse_stamp(stamp: Any) -> "float | None":
    """The UTC time of a ``shared_at`` ("2026-12-16T14:03:12Z"), or None."""
    if not isinstance(stamp, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(stamp, _STAMP_FMT)))
    except (ValueError, OverflowError):
        return None


def format_stamp(t: float) -> str:
    return time.strftime(_STAMP_FMT, time.gmtime(int(t)))


def stamp(known: Iterable[Any] = (), now: "float | None" = None) -> str:
    """A Lamport-style ``shared_at``: the later of now and one second after every
    stamp in ``known`` (the file's and this machine's record's), so a Share always
    beats every arrangement its bench had seen, whatever the clocks say."""
    t = int(time.time() if now is None else now)
    for k in known:
        s = parse_stamp(k)
        if s is not None:
            t = max(t, int(s) + 1)
    return format_stamp(t)


def stamp_ahead(shared_at: Any, now: "float | None" = None) -> bool:
    """Whether ``shared_at`` lies more than a day ahead of this bench's clock."""
    s = parse_stamp(shared_at)
    return s is not None and s > (time.time() if now is None else now) + AHEAD_S


def stamp_parts(shared_by: Any, shared_at: Any, *, year: bool = True) -> tuple[str, str]:
    """``(who, date)`` of a shared arrangement for the UI: the bench label ("a
    colleague" when there is none) and "16 Dec 2026" (``year`` False: "16 Dec"), or
    "" when the stamp is unreadable or more than a day ahead of this clock (logged
    once)."""
    who = shared_by if isinstance(shared_by, str) and shared_by else "a colleague"
    s = parse_stamp(shared_at)
    if s is None or stamp_ahead(shared_at):
        if s is not None and shared_at not in _AHEAD_LOGGED:
            _AHEAD_LOGGED.add(shared_at)
            log.warning("an arrangement shared by %s is stamped %s, more than a day "
                        "ahead of this computer's clock", who, shared_at)
        return who, ""
    g = time.gmtime(int(s))
    return who, f"{g.tm_mday} {_MONTHS[g.tm_mon - 1]}" + (f" {g.tm_year}" if year else "")


def stamp_text(shared_by: Any, shared_at: Any, *, year: bool = True) -> str:
    """"LABOR-1 shared on 16 Dec 2026" for a status line; without the date when the
    stamp is unreadable or more than a day ahead of this clock (logged once)."""
    who, date = stamp_parts(shared_by, shared_at, year=year)
    return f"{who} shared on {date}" if date else f"{who} shared"


def order(info: "dict | None") -> tuple:
    """The order of two shared arrangements: the later ``shared_at``, then
    ``shared_by``, then the signature, so every bench picks the same one."""
    if not info:
        return (-math.inf, "", "")
    s = parse_stamp(info.get("shared_at"))
    by = info.get("shared_by")
    return (s if s is not None else -math.inf, by if isinstance(by, str) else "",
            signature(info["tree"]) if valid(info.get("tree")) else "")


def file_key(data: Any) -> tuple[str, Any]:
    """``(status, key)`` of a layout file's ``arrangement``: "none" (no key, or no
    file), "valid" (a format-1 tree), "newer" (a later format: needs a newer
    ferroDAC) or "invalid" (logged once per content). Neither of the last two is
    ever applied or replaced, except by an explicit Share."""
    key = data.get(KEY) if isinstance(data, dict) else None
    if key is None:
        return "none", None
    why = check(key)
    if not why:
        return "valid", key
    if why == "newer":
        return "newer", key
    sig = hashlib.sha256(json.dumps(key, sort_keys=True, default=str)
                         .encode("utf-8")).hexdigest()
    if sig not in _INVALID_LOGGED:
        _INVALID_LOGGED.add(sig)
        log.warning("a layout file's shared arrangement is invalid (%s); it is kept "
                    "as it is and not applied", why)
    return "invalid", key


def key_info(key: dict, blobs: "dict | None" = None) -> dict:
    """The shared-arrangement info of a valid key: the tree as received (unknown
    keys kept, ``shared_by``/``shared_at`` taken out), its stamp and the Legacy
    blobs written with it."""
    tree = {k: copy.deepcopy(v) for k, v in key.items() if k not in ("shared_by",
                                                                     "shared_at")}
    return {"tree": tree, "from": "key", "shared_by": key.get("shared_by"),
            "shared_at": key.get("shared_at"), "blobs": copy.deepcopy(blobs or {})}


def key_of(info: dict) -> dict:
    """The ``arrangement`` key that writes ``info`` back: its tree as received,
    then ``shared_by`` and ``shared_at``."""
    out = copy.deepcopy(info["tree"])
    out.pop("shared_by", None)
    out.pop("shared_at", None)
    out["shared_by"] = info.get("shared_by")
    out["shared_at"] = info.get("shared_at")
    return out


def new_key(tree: Tree, shared_by: str, shared_at: str) -> dict:
    """The ``arrangement`` key of a tree made the shared one here (a new layout, a
    Share): canonical, stamped."""
    return {**canonical(tree), "shared_by": shared_by, "shared_at": shared_at}


def file_blobs(data: Any) -> dict:
    """``{"workspace": blob, "groups": {id: blob}}`` of a layout file: the Legacy
    copy that goes with its arrangement."""
    blob, groups = _session_blobs(data)
    return {"workspace": blob, "groups": dict(groups)}


def panel_rows_of(layout: Any) -> list:
    """(id, kind, group) of each panel of a layout dict, in ``panels[]`` order (what
    ``fit`` takes); entries of the wrong type are left out."""
    panels = layout.get("panels") if isinstance(layout, dict) else None
    rows = []
    for p in panels if isinstance(panels, list) else ():
        if isinstance(p, dict) and isinstance(p.get("id"), str):
            g = p.get("group")
            rows.append((p["id"], str(p.get("kind") or ""),
                         g if isinstance(g, str) and g else None))
    return rows


def effective_shared(data: Any, rec: "dict | None", rows: list, *,
                     trust_record: bool = True, not_after: "float | None" = None,
                     fallback: Any = None) -> dict:
    """The shared arrangement of a layout at an open (DESIGN §8.5.4), the first rule
    that applies:

    1. the file ``data`` has a valid format-1 ``arrangement``: it is adopted, unless
       this machine's record ``rec`` holds one from a key with a later stamp (an
       older bench or a restored older copy put the earlier one there). A key
       stamped after ``not_after`` (the catch-up: later than the open) is passed
       over: a later Share waits for the next open; ``not_after`` = -inf (the
       catch-up after an arrangement gesture) passes over every key;
    2. ``rec`` holds a shared arrangement that still fits the layout
       (``record_fits``: half the panels this bench last saw in it, with their
       kinds): it is used, whatever its source — a file without
       a key, or with one of a later format or an invalid one, changes nothing
       here (``trust_record`` False: a solo project whose file was written since
       by someone else, which shows its file's arrangement as 1.4.2 did);
    3. the tree decoded from the file's blobs (``fallback``'s when the file could
       not be read), pruned to the layout's panels: ``from: blob``;
    4. nothing to decode: every panel side by side (place extras), ``from: none``.

    Returns ``{"tree", "from", "shared_by", "shared_at", "blobs", "rule"}`` (rule
    1-4; "1r" for rule 1 keeping the record's later key). Raises BlobError when
    rule 3's blob cannot be decoded."""
    have = info_of(rec)
    status, key = file_key(data)
    if status == "valid":
        info = key_info(key, file_blobs(data))
        s = parse_stamp(info["shared_at"])
        later = not_after is not None and (s > not_after if s is not None
                                           else math.isinf(not_after))
        if not later:
            if (have is not None and have["from"] == "key" and order(have) > order(info)
                    and record_fits(rec, rows)):
                return {**have, "rule": "1r"}
            return {**info, "rule": 1}
    if have is not None and trust_record and record_fits(rec, rows):
        return {**have, "rule": 2}
    src = data if isinstance(data, dict) else fallback
    tree, _floating = tree_from_session(src)
    shown = fit(tree, rows)
    if tree_leaves(tree) and set(tree_leaves(tree)) & set(tree_leaves(shown)):
        return {"tree": shown, "from": "blob", "shared_by": None, "shared_at": None,
                "blobs": {}, "rule": 3}
    return {"tree": shown, "from": "none", "shared_by": None, "shared_at": None,
            "blobs": {}, "rule": 4}


def info_of(rec: "dict | None") -> "dict | None":
    """The shared-arrangement info a store record holds, or None."""
    if not isinstance(rec, dict) or not valid(rec.get("shared")):
        return None
    frm = rec.get("from")
    blobs = rec.get("blobs")
    frm = frm if frm in ("key", "blob", "none") else "blob"
    return {"tree": rec["shared"], "from": frm,
            "shared_by": rec.get("shared_by"), "shared_at": rec.get("shared_at"),
            "blobs": blobs if isinstance(blobs, dict) else {},
            "own": frm != "key" and rec.get("own") is True}


def restore_for(data: Any, rec: "dict | None") -> "dict | None":
    """The shared arrangement a content write puts back into the file ``data``
    (None: none). Only one this machine pinned from a key, with its own stamp and
    blobs, and only when the file has no ``arrangement`` (an older bench dropped
    it) or a valid format-1 one stamped earlier. A key of a later format or an
    invalid one is written back unchanged; a tree decoded from a blob and this
    bench's local tree are never written by a restore."""
    have = info_of(rec)
    if have is None or have["from"] != "key":
        return None
    status, key = file_key(data)
    if status == "none":
        return have
    if status == "valid" and order(have) > order(key_info(key)):
        return have
    return None


def _ordered(out: dict) -> dict:
    """``out`` with its ``arrangement`` as the last top-level key, so a Share and a
    colleague's content edit fall in separate git hunks."""
    if KEY in out:
        out[KEY] = out.pop(KEY)
    return out


def _group_panels(layout: Any) -> dict:
    """{group id: its panel entry} of a layout dict."""
    panels = layout.get("panels") if isinstance(layout, dict) else None
    return {p["id"]: p for p in (panels if isinstance(panels, list) else ())
            if isinstance(p, dict) and p.get("kind") == "group"
            and isinstance(p.get("id"), str)}


def content_write(data: Any, layout: dict, restore: "dict | None" = None,
                  order: "dict | None" = None) -> dict:
    """What a content write puts in a shared layout file (a project with
    colleagues; DESIGN §8.5.4): a read-modify-write of the file ``data`` (None when
    it is missing). ``layout`` is the live content; each group's ``state["dock"]``
    is the file's for a group the file has, the live one for a new group, the
    record's with a ``restore``. ``arrangement`` and ``dock.workspace`` are the
    file's, or the restore's with its blobs. ``panel_order`` is ``order`` (PR 15:
    the channels' order, core.panelorder.merged; none: no key). ``devices``,
    ``dock.geometry``, ``dock.window`` and every other key are the file's: never
    this bench's. A missing file is written anew with no devices and no window."""
    out = copy.deepcopy(data) if isinstance(data, dict) else {"version": 1, "devices": []}
    layout = copy.deepcopy(layout)
    filed = _group_panels(data.get("layout") if isinstance(data, dict) else None)
    rgroups = ((restore.get("blobs") or {}).get("groups") or {}) if restore else {}
    for gid, entry in _group_panels(layout).items():
        st = entry.get("state")
        st = dict(st) if isinstance(st, dict) else {}
        if gid in rgroups and rgroups[gid]:
            st["dock"] = rgroups[gid]
        elif gid in filed:
            fst = filed[gid].get("state")
            fblob = fst.get("dock") if isinstance(fst, dict) else None
            if fblob is None:
                st.pop("dock", None)
            else:
                st["dock"] = fblob
        if st:
            entry["state"] = st
        else:
            entry.pop("state", None)
    out["layout"] = layout
    if restore is not None:
        out[KEY] = key_of(restore)
        rblob = (restore.get("blobs") or {}).get("workspace")
        if rblob:
            dock = out.get("dock")
            dock = dict(dock) if isinstance(dock, dict) else {}
            dock["workspace"] = rblob
            out["dock"] = dock
    panelorder.put(out, order)
    return _ordered(out)


def new_layout_write(data: Any, layout: dict, workspace_blob: "str | None",
                     key: dict, order: "dict | None" = None) -> dict:
    """A new shared layout (Add layout, a first "Default", "Working layout <host>",
    sharing a project): the live content and blobs, the arrangement on screen as
    its stamped ``key``, the channels' order ``order`` (``panel_order``),
    ``"devices": []`` and no window. Unknown top-level keys of a file it replaces
    are kept."""
    out = copy.deepcopy(data) if isinstance(data, dict) else {}
    out["version"] = out.get("version", 1)
    out["devices"] = []
    out["layout"] = copy.deepcopy(layout)
    dock = out.get("dock")
    dock = {k: v for k, v in dock.items() if k not in ("geometry", "window")} \
        if isinstance(dock, dict) else {}
    if workspace_blob:
        dock["workspace"] = workspace_blob
    else:
        dock.pop("workspace", None)
    out["dock"] = dock
    panelorder.put(out, order)
    out[KEY] = key
    return _ordered(out)


def solo_write(data: Any, session: dict, key: "dict | None",
               order: "dict | None" = None) -> dict:
    """A solo project's layout file (DESIGN §8.5.4, Q-A6): a read-modify-write of the
    file ``data`` with this bench's ``session`` (devices, layout, window and blobs,
    as 1.4.2 wrote), the channels' order ``order`` (``panel_order``) and its
    arrangement as the stamped ``key``. A key of a later format or an invalid one in
    the file is kept unchanged; every other key too."""
    out = copy.deepcopy(data) if isinstance(data, dict) else {}
    out["version"] = out.get("version", session.get("version", 1))
    out["devices"] = session.get("devices", [])
    out["layout"] = session.get("layout", {})
    dock = out.get("dock")
    dock = dict(dock) if isinstance(dock, dict) else {}
    dock.update(session.get("dock") or {})
    out["dock"] = dock
    panelorder.put(out, order)
    if key is not None and file_key(data)[0] not in ("newer", "invalid"):
        out[KEY] = key
    return _ordered(out)


def share_write(data: Any, key: dict, blobs: "dict | None") -> dict:
    """What Share arrangement writes into a shared layout file (DESIGN §8.5.6, PR
    14c): a read-modify-write of the file ``data`` that sets only its
    ``arrangement`` (``key``, stamped), ``dock.workspace`` and the ``state["dock"]``
    of each group the file has (``blobs``: ``{"workspace": b64, "groups": {id:
    b64}}``, the Legacy copy of the arrangement at the sharer's size). Everything
    else stays as the file holds it: its content too, also a colleague's newer
    content that this dashboard does not show yet, so ``canonical_layout`` of the
    file does not change. A group the file does not have gets nothing, nor does a
    group entry without a ``state`` object (adding one would change the content)."""
    out = copy.deepcopy(data) if isinstance(data, dict) else {}
    blobs = blobs if isinstance(blobs, dict) else {}
    ws = blobs.get("workspace")
    if isinstance(ws, str) and ws:
        dock = out.get("dock")
        dock = dict(dock) if isinstance(dock, dict) else {}
        dock["workspace"] = ws
        out["dock"] = dock
    groups = blobs.get("groups")
    for gid, entry in _group_panels(out.get("layout")).items():
        blob = groups.get(gid) if isinstance(groups, dict) else None
        st = entry.get("state")
        if isinstance(blob, str) and blob and isinstance(st, dict):
            entry["state"] = {**st, "dock": blob}
    out[KEY] = key
    return _ordered(out)


def newer_key(data: Any, rec: "dict | None") -> "dict | None":
    """The shared arrangement a layout file ``data`` holds when it is later than the
    one this machine pinned for the layout (``rec``): a Share that arrived while
    the layout is open, shown at its next open (DESIGN §8.5.6). None when the file
    has no valid format-1 key, or not a later one."""
    status, key = file_key(data)
    if status != "valid":
        return None
    info = key_info(key, file_blobs(data))
    return info if order(info) > order(info_of(rec)) else None


#: has_git_remote's last answer per project folder (kept while .git/config is locked)
_REMOTE_SEEN: dict[str, bool] = {}


def _git_config_path(path: str) -> "str | None":
    """The config file of the git repository in the folder ``path`` (None: no
    ``.git``). A ``.git`` file (a linked worktree, a submodule) points to its git
    dir; a worktree's config is the main repository's (its ``commondir``). Raises
    OSError when ``.git`` exists but cannot be read."""
    gitdir = os.path.join(path, ".git")
    if not os.path.lexists(gitdir):
        return None
    if not os.path.isdir(gitdir):                  # a worktree or submodule pointer
        with open(gitdir, encoding="utf-8", errors="replace") as fh:
            line = fh.read().strip()
        if not line.startswith("gitdir:"):
            return None                            # not a repository git can open
        gitdir = os.path.normpath(os.path.join(path, line[len("gitdir:"):].strip()))
        common = os.path.join(gitdir, "commondir")
        if os.path.isfile(common):                 # a linked worktree: the main config
            with open(common, encoding="utf-8", errors="replace") as fh:
                gitdir = os.path.normpath(os.path.join(gitdir, fh.read().strip()))
    return os.path.join(gitdir, "config")


def has_git_remote(path: str) -> bool:
    """Whether the project folder ``path`` is a git repository with a remote (a
    local clone of a hub project, a project pushed elsewhere): its git config names
    one. Read directly, so it costs no git process; a linked worktree's config is
    its main repository's. Never raises.

    When ``.git`` exists but its config cannot be read (a lock by an antivirus,
    backup or sync tool on Windows), the last answer for the folder stands, and
    True when there is none: "colleagues" is the side that never writes this
    bench's window, devices or arrangement into a layout file."""
    key = os.path.normcase(os.path.abspath(path))
    try:
        config = _git_config_path(path)
        if config is None:
            found = False
        else:
            try:
                with open(config, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except FileNotFoundError:              # no config (yet): no remote either
                text = ""
            found = re.search(r'^\s*\[remote\s+"[^"]*"\s*\]', text, re.M) is not None
    except OSError:
        found = _REMOTE_SEEN.get(key, True)       # (rate-limited: read at each autosave)
        report(log, "git settings of a project", key=key,
               taken_as="shared" if found else "not shared")
        return found
    _REMOTE_SEEN[key] = found
    return found


def has_colleagues(project: Any) -> bool:
    """Whether a project has colleagues to share layouts with: a hub project, or one
    with a git remote (DESIGN §8.5.2). A solo project (neither) keeps 1.4.2's
    layouts, with the arrangement stored as a tree (Q-A6)."""
    if project is None:
        return False
    if getattr(project, "is_hub", False):
        return True
    path = getattr(project, "path", None)
    return bool(path) and has_git_remote(path)


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())
