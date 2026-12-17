"""The arrangement engine on the widgets (DESIGN §8.5.3): capture, build, the size
pass, the synchronous Keeper and the gesture watcher.

The intended arrangement of the dashboard is a tree of fractions
(``core.arrangement``). Pixels are derived from it, never the other way round:

- **Build** puts the docks of an area into the tree's structure (splits, tab stacks).
- **The size pass** computes every visible cell from the area's current size and
  sets them all with two ``resizeDocks`` calls.
- **The Keeper** (one per area: the workspace and each group box's inner area) runs
  the size pass in the area's own ``Resize`` event and activates the layout, so the
  frame painted after a resize, a maximise or full screen is already right. Qt has
  done its own fit by then (the widget's layout sees the event before its filters).
- **Gestures** are the only thing that changes the intent, and only the part they
  touched: a separator drag takes the measured fractions of the one split it
  dragged (between two dock areas: the shares of those two); a tab clicked, wheeled
  to or moved updates that stack; a dock moved in Edit layout replaces the smallest
  subtree whose structure changed; a legend dragged aside takes its new place (a
  fraction of its plot, PR 15). A resize, full screen, a clamp or a restore never
  changes it. Every gesture starts with a user's press (or a wheel or a key on a tab
  bar); programmatic dock changes (build, restore, adding or moving a panel) raise
  a guard, and a press under it is ignored.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import Any

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtWidgets import QApplication, QDockWidget, QMainWindow, QStyle, QTabBar

from ..core import arrangement as A

log = logging.getLogger("ferrodac.arrangement")

H, V = Qt.Orientation.Horizontal, Qt.Orientation.Vertical
AREA_ENUM = {
    "top": Qt.DockWidgetArea.TopDockWidgetArea,
    "bottom": Qt.DockWidgetArea.BottomDockWidgetArea,
    "left": Qt.DockWidgetArea.LeftDockWidgetArea,
    "right": Qt.DockWidgetArea.RightDockWidgetArea,
}
_HOOKED = "_fd_arrangement_hook"
#: the events on a dock or a tab bar that may start a gesture
_GESTURE_EVENTS = (QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.KeyPress)
#: a separator that moved less than this (pixels, against the intent) was clicked
CLICK_PX = 1.5


# --------------------------------------------------------------------------- #
#  the programmatic-change guard (GUI thread only)
# --------------------------------------------------------------------------- #
_depth = 0


@contextmanager
def programmatic() -> Iterator[None]:
    """Mark a programmatic dock change (a build, a size pass, a restore, a panel
    added, removed or moved): a press inside one is not a gesture. Every gesture
    starts with a user's press and is taken at the mouse-up, never from a Qt signal
    (dockLocationChanged fires for the app's own moves too), so nothing needs to be
    muted after the block ends."""
    global _depth
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1


def in_programmatic() -> bool:
    return _depth > 0


# --------------------------------------------------------------------------- #
#  reading the widgets
# --------------------------------------------------------------------------- #
def panel_docks(area: QMainWindow) -> dict[str, QDockWidget]:
    """{panel id: dock} of a WorkspaceArea."""
    fn = getattr(area, "panel_docks", None)
    return fn() if fn is not None else {}


def separator(area: QMainWindow) -> int:
    return area.style().pixelMetric(QStyle.PixelMetric.PM_DockWidgetSeparatorExtent,
                                    None, area)


def capture(area: QMainWindow) -> "dict | None":
    """The area's arrangement as it is now (``{"areas": ...}``), read from Qt's own
    layout state (``saveState``: the sizes and order the layout holds, whatever the
    widgets show mid-animation), fitted to the area's docks. None when Qt's state
    cannot be read (logged)."""
    blob = bytes(area.saveState().toBase64().data()).decode("ascii")
    try:
        scope, _floating = A.decode_state(blob)
    except A.BlobError:
        log.warning("the arrangement of %s could not be read", area.objectName() or "an area",
                    exc_info=True)
        return None
    tree = A.fit({"areas": scope["areas"]}, [(pid, "", None) for pid in panel_docks(area)])
    return {"areas": tree["areas"]}


def _rect_of(dock: QDockWidget) -> "QRect | None":
    g = dock.geometry()
    if dock.isHidden() or g.x() < 0 or g.y() < 0 or g.width() <= 0 or g.height() <= 0:
        return None                               # parked behind a tab
    return g


def _direct_bars(area: QMainWindow) -> list[QTabBar]:
    """The area's own tab bars (Qt makes one per tab stack, as direct children)."""
    return area.findChildren(QTabBar, options=Qt.FindChildOption.FindDirectChildrenOnly)


def _bars(area: QMainWindow) -> list[QTabBar]:
    return [b for b in _direct_bars(area) if b.isVisible() and b.count() > 1]


def _bar_docks(bar: QTabBar, docks: dict) -> list:
    """The panel ids of a tab bar's tabs, in tab order (tabData is the dock's C++
    pointer in PySide6; else a unique title)."""
    import shiboken6
    by_ptr = {shiboken6.getCppPointer(d)[0]: pid for pid, d in docks.items()}
    out = []
    for i in range(bar.count()):
        pid = by_ptr.get(bar.tabData(i))
        if pid is None:
            hits = [p for p, d in docks.items() if d.windowTitle() == bar.tabText(i)]
            pid = hits[0] if len(hits) == 1 else None
        out.append(pid)
    return out


def node_rects(area: QMainWindow, scope: dict) -> dict:
    """{id(node): QRect} of every node of a scope as the widgets show it: the union
    of its visible docks (and of a tab stack's tab bar)."""
    docks = panel_docks(area)
    bars = {}
    for bar in _bars(area):
        pids = _bar_docks(bar, docks)
        if None not in pids:
            bars[frozenset(pids)] = bar.geometry()
    out: dict = {}

    def walk(node) -> "QRect | None":
        if "panel" in node:
            d = docks.get(node["panel"])
            r = _rect_of(d) if d is not None else None
        elif "tabs" in node:
            r = None
            for pid in node["tabs"]:
                d = docks.get(pid)
                g = _rect_of(d) if d is not None else None
                if g is not None:
                    r = g if r is None else r.united(g)
            bar = bars.get(frozenset(node["tabs"]))
            if bar is not None:
                r = bar if r is None else r.united(bar)
        else:
            r = None
            for child in node["items"]:
                g = walk(child)
                if g is not None:
                    r = g if r is None else r.united(g)
        if r is not None:
            out[id(node)] = r
        return r
    for a in (scope.get("areas") or {}).values():
        walk(a["node"])
    return out


def measure(area: QMainWindow, scope: dict) -> dict:
    """What the widgets show of ``scope``'s structure, as fractions (``{"areas":
    ...}``): each split's children's extents along its axis, each area's share. For
    tests and the hit test; the structure is the intent's."""
    rects = node_rects(area, scope)
    out = copy.deepcopy(scope)
    bbox = {}

    def mirror(src, dst):                    # the copy's sizes from the source's rects
        if "split" in src:
            ext = []
            for child in src["items"]:
                r = rects.get(id(child))
                ext.append(0 if r is None else (r.width() if src["split"] == "h"
                                                else r.height()))
            if sum(ext) > 0:
                dst["sizes"] = [e / sum(ext) for e in ext]
            for s, d in zip(src["items"], dst["items"], strict=False):
                mirror(s, d)
    for name, a in (scope.get("areas") or {}).items():
        mirror(a["node"], out["areas"][name]["node"])
        r = rects.get(id(a["node"]))
        if r is not None:
            bbox[name] = r
    tv = sum(bbox[a].height() for a in ("top", "bottom") if a in bbox)
    mid = [bbox[a].height() for a in ("left", "right") if a in bbox]
    tv += max(mid) if mid else 0
    th = sum(bbox[a].width() for a in ("left", "right") if a in bbox)
    for name in out.get("areas") or {}:
        r = bbox.get(name)
        if r is None:
            continue
        if name in ("top", "bottom"):
            out["areas"][name]["size"] = r.height() / tv if tv else 1.0
        else:
            out["areas"][name]["size"] = r.width() / th if th else 1.0
    return out


def clamped(area: QMainWindow) -> list[str]:
    """The panels of an area that Qt holds at their minimum size (a clamp)."""
    out = []
    for pid, d in panel_docks(area).items():
        g = _rect_of(d)
        if g is None:
            continue
        m = d.minimumSizeHint().expandedTo(d.minimumSize())
        if g.width() <= m.width() or g.height() <= m.height():
            out.append(pid)
    return sorted(out)


# --------------------------------------------------------------------------- #
#  one area: build, the size pass, the Keeper
# --------------------------------------------------------------------------- #
class AreaKeeper(QObject):
    """One area's intended arrangement (``{"areas": ...}``) and its Keeper: the size
    pass runs synchronously in the area's Resize event."""

    def __init__(self, area: QMainWindow, scope_id: str, arranger: "Arranger"):
        super().__init__(area)
        self.area = area
        self.scope_id = scope_id
        self.scope: dict = {"areas": {}}
        self.pending_fronts: list[str] = []
        self.passes = 0
        self._arranger = arranger
        self._in_pass = False
        area.installEventFilter(self)

    def eventFilter(self, obj, ev):  # noqa: N802
        if obj is self.area:
            t = ev.type()
            if t == QEvent.Type.Resize:
                self.size_pass(activate=True)
            elif t == QEvent.Type.Show and self.pending_fronts:
                # the Resize delivered by show() comes before the area is visible:
                # the one-shot front tabs are raised here, the layout active by now
                self.size_pass(activate=True)
            elif (t == QEvent.Type.MouseButtonPress
                  and ev.button() == Qt.MouseButton.LeftButton):
                self._arranger._area_pressed(self, ev.position().toPoint())
        return False

    def build(self) -> None:
        """Put the area's docks into the intended structure: every dock removed,
        each area started with its first leaf, the splits made top-down (a dock is
        split only before it becomes part of a sub-split or a tab stack), the tab
        stacks last, then every dock shown. The front tabs go on a one-shot list the
        first laid-out size pass raises (raise_ does nothing before the area's tab
        bar exists)."""
        if not _alive(self.area):
            return
        docks = panel_docks(self.area)
        if set(docks) != set(A.scope_leaves(self.scope)):
            return
        stacks: list[dict] = []

        def expand(node):
            if "split" in node:
                o = H if node["split"] == "h" else V
                reps = [A.first_leaf(c) for c in node["items"]]
                for a, b in pairwise(reps):
                    self.area.splitDockWidget(docks[a], docks[b], o)
                for c in node["items"]:
                    expand(c)
            elif "tabs" in node:
                stacks.append(node)

        with programmatic():
            for d in docks.values():
                self.area.removeDockWidget(d)
            for name, a in self.scope["areas"].items():
                node = a["node"]
                if "split" in node:
                    o = H if node["split"] == "h" else V
                else:
                    o = H if name in ("top", "bottom") else V
                self.area.addDockWidget(AREA_ENUM[name], docks[A.first_leaf(node)], o)
                expand(node)
            for node in stacks:
                tabs = node["tabs"]
                for a, b in pairwise(tabs):
                    self.area.tabifyDockWidget(docks[a], docks[b])
            for d in docks.values():
                d.show()
        self.pending_fronts = [n.get("current") or n["tabs"][0] for n in stacks]
        self._arranger._hook_area(self)

    def size_pass(self, activate: bool = False) -> bool:
        """Set every visible cell to its share of the area's current size (two
        resizeDocks calls: every cell must be passed, resizeDocks walks up from each
        leaf). Raises the one-shot front tabs once the area is laid out and shown.
        Nothing when the area's docks are not the intent's (a content change or an
        open is under way: it applies afterwards). True when it ran."""
        if self._in_pass or not _alive(self.area):
            return False
        docks = panel_docks(self.area)
        if not docks or set(docks) != set(A.scope_leaves(self.scope)):
            return False
        w, h = self.area.width(), self.area.height()
        if w <= 0 or h <= 0:
            return False
        self._in_pass = True
        try:
            with programmatic():
                if self.pending_fronts and self.area.isVisible():
                    for pid in self.pending_fronts:
                        if pid in docks:
                            docks[pid].raise_()
                    self.pending_fronts = []
                cells = A.cells(self.scope, w, h, separator(self.area))
                ds = [docks[p] for p in cells if p in docks]
                if ds:
                    self.area.resizeDocks(ds, [max(1, cells[d][0]) for d in cells
                                               if d in docks], H)
                    self.area.resizeDocks(ds, [max(1, cells[d][1]) for d in cells
                                               if d in docks], V)
                if activate:
                    lay = self.area.layout()
                    if lay is not None:
                        lay.activate()
            self.passes += 1
        finally:
            self._in_pass = False
        self._arranger._hook_area(self)
        return True


# --------------------------------------------------------------------------- #
#  the dashboard: every area, the intent, the gestures
# --------------------------------------------------------------------------- #
class Arranger(QObject):
    """The dashboard's intended arrangement and the Keepers that hold it on screen.

    ``changed`` is emitted after a gesture changed the intent (the app saves this
    bench's arrangement record and its working session). The app applies a tree at
    every open (``apply``, then ``first_pass`` before the window paints); after an
    import nobody arranged in the same turn, what Qt shows is adopted on the next
    turn."""

    changed = Signal()
    #: the intent was fitted to a change of the panels (one added, removed, or moved
    #: into or out of a group), or an import nobody arranged was adopted: what is on
    #: screen may now be the shared arrangement, or no longer (the chip, §8.5.6)
    fitted = Signal()

    def __init__(self, dashboard, workspace: QMainWindow, parent=None):
        super().__init__(parent)
        self._dash = dashboard
        self._ws = workspace
        self._tree: dict = A.empty_tree()
        self._keepers: dict[str, AreaKeeper] = {"": AreaKeeper(workspace, "", self)}
        self._edit = False
        self._stale = False                      # an import nobody has arranged yet
        self._gesture: dict[str, Any] = {}
        self._mouse = QTimer(self)
        self._mouse.setInterval(30)
        self._mouse.timeout.connect(self._poll_mouse)
        dashboard.on_panels_changed = self._content_changed
        dashboard.on_legend_moved = self._legend_moved

    # -- the intent ----------------------------------------------------------
    @property
    def ready(self) -> bool:
        """The intent fits the panels on screen: no import is waiting to be
        arranged (``_stale``, until the open arranges it or the next turn adopts
        it)."""
        return not self._stale

    @property
    def busy(self) -> bool:
        """A gesture is under way: pressed, not yet taken."""
        return bool(self._gesture) or self._mouse.isActive()

    def tree(self) -> dict:
        """A copy of the intended arrangement (canonical, fitted to the panels)."""
        return copy.deepcopy(self._tree)

    def panel_rows(self) -> list:
        """(id, kind, group) of every panel, in layout.panels[] order."""
        return [(p.panel_id, p.kind, self._dash.group_of(p.panel_id))
                for p in self._dash.panels()]

    def kinds(self) -> dict:
        return A.kinds_of(self.panel_rows())

    def keeper(self, scope_id: str = "") -> "AreaKeeper | None":
        return self._keepers.get(scope_id)

    def _sync_keepers(self) -> None:
        live = {}
        for p in self._dash.panels():
            area = getattr(p, "area", None)
            if p.kind == "group" and isinstance(area, QMainWindow):
                live[p.panel_id] = area
        for gid in list(self._keepers):
            if gid and (gid not in live or self._keepers[gid].area is not live[gid]):
                k = self._keepers.pop(gid)
                if _alive(k):
                    k.area.removeEventFilter(k)
                    k.deleteLater()
        for gid, area in live.items():
            if gid not in self._keepers:
                self._keepers[gid] = AreaKeeper(area, gid, self)
        for sid, k in self._keepers.items():
            k.scope = (self._tree if not sid else
                       (self._tree.get("groups") or {}).get(sid) or {"areas": {}})

    def apply(self, tree: "dict | None") -> None:
        """Make ``tree`` (fitted to the panels: pruned, extras placed) the intent and
        build every area: the workspace first, then each group. Sizes follow in
        ``first_pass`` (and in every Keeper's resize)."""
        self._tree = A.fit(tree, self.panel_rows())
        self._stale = False
        self._sync_keepers()
        self._keepers[""].build()
        for sid, k in self._keepers.items():
            if sid:
                k.build()
        self._place_legends()

    def adopt(self) -> None:
        """Take what the widgets show as the intent: after a blob was restored the
        1.4.2 way (the decoder failed), the one capture not caused by a gesture.
        The layouts are activated first, so a dock just added has its laid-out size,
        and the first pass then holds the screen to what was read."""
        self._activate_all()
        tree = A.empty_tree()
        tree["areas"] = (capture(self._ws) or {}).get("areas") or {}
        for p in self._dash.panels():
            area = getattr(p, "area", None)
            if p.kind == "group" and isinstance(area, QMainWindow):
                tree["groups"][p.panel_id] = capture(area) or {"areas": {}}
            place = p.legend_place() if hasattr(p, "legend_place") else None
            if place is not None:
                A.set_legend(tree, p.panel_id, place)
        self._tree = A.fit(tree, self.panel_rows())
        self._stale = False
        self._sync_keepers()
        self.first_pass()

    def _activate_all(self) -> None:
        win = self._ws.window()
        with programmatic():
            for lay in (win.layout() if win is not self._ws else None, self._ws.layout()):
                if lay is not None:
                    lay.activate()
            for p in self._dash.panels():
                area = getattr(p, "area", None)
                if p.kind == "group" and isinstance(area, QMainWindow):
                    for lay in (p.layout(), area.layout()):
                        if lay is not None:
                            lay.activate()

    def first_pass(self) -> None:
        """The synchronous first size pass of an open, before the window paints:
        activate the main window's layout, then the workspace's, size the
        workspace, then activate and size each group area (its inner size is right
        only after the outer pass)."""
        win = self._ws.window()
        with programmatic():
            for lay in (win.layout() if win is not self._ws else None, self._ws.layout()):
                if lay is not None:
                    lay.activate()
            self._keepers[""].size_pass(activate=True)
            for sid, k in self._keepers.items():
                if not sid:
                    continue
                panel = self._dash.panel(sid)
                if panel is not None and panel.layout() is not None:
                    panel.layout().activate()
                lay = k.area.layout()
                if lay is not None:
                    lay.activate()
                k.size_pass(activate=True)

    def size_all(self) -> None:
        for k in list(self._keepers.values()):
            k.size_pass(activate=True)

    def rebuild(self) -> None:
        """Put every dock back where the intent has it (after _redock_strays docked
        a panel a lost drag had stranded) — a rebuild, not a capture."""
        if not self.ready:
            return
        self._sync_keepers()
        for k in self._ordered_keepers():
            k.build()
        self.first_pass()

    def _ordered_keepers(self) -> list:
        return [self._keepers[""]] + [k for s, k in self._keepers.items() if s]

    # -- content changes -----------------------------------------------------
    def _content_changed(self, why: str = "") -> None:
        """A panel was added, removed or moved into or out of a group (content): the
        intent is fitted (prune, place extras), never measured."""
        if why == "import":
            self._stale = True
            QTimer.singleShot(0, self, self._settle_import)
            return
        if self._stale:
            return
        self._tree = A.fit(self._tree, self.panel_rows())
        self._sync_keepers()
        for k in self._ordered_keepers():
            k.build()
        self.first_pass()
        self.fitted.emit()

    def _settle_import(self) -> None:
        """An import that no open arranged in the same turn: what Qt shows becomes
        the intent (as 1.4.2 showed it), so nothing on screen moves."""
        if self._stale and _alive(self._ws):
            self.adopt()
            self.fitted.emit()

    # -- legends (PR 15) ---------------------------------------------------------
    def _place_legends(self) -> None:
        """Put each panel's legend where the intent has it (its default place when
        the intent names none). Programmatic: never a gesture."""
        legends = A.legends_of(self._tree)
        with programmatic():
            for p in self._dash.panels():
                if hasattr(p, "place_legend"):
                    want = legends.get(p.panel_id)
                    if p.legend_place() != want:
                        p.place_legend(want)

    def _legend_moved(self, pid: str) -> None:
        """The user finished dragging the legend of panel ``pid`` aside: its place
        joins the intent (a gesture, like a separator drag)."""
        if not self.ready or in_programmatic():
            return
        panel = self._dash.panel(pid)
        place = panel.legend_place() if hasattr(panel, "legend_place") else None
        if place is not None and A.set_legend(self._tree, pid, place):
            self.changed.emit()

    # -- edit mode -------------------------------------------------------------
    def set_edit_mode(self, on: bool) -> None:
        """Leaving Edit layout compares the structure once more (a safety net for a
        missed gesture); fractions are never compared across the session. Not muted
        by the guard: leaving is the user's act, and a build only ever puts the
        intended structure on screen."""
        on = bool(on)
        was, self._edit = self._edit, on
        if was and not on and self.ready:
            changed = False
            for sid, k in self._keepers.items():
                changed |= self._merge_measured(sid, k)
            if changed:
                self.changed.emit()

    # -- gestures --------------------------------------------------------------
    def _hook_area(self, keeper: AreaKeeper) -> None:
        """Watch the presses on the area's docks (their title bars, in Edit layout)
        and tab bars."""
        for d in panel_docks(keeper.area).values():
            if not d.property(_HOOKED):
                d.installEventFilter(self)
                d.setProperty(_HOOKED, True)
        for bar in _direct_bars(keeper.area):
            if not bar.property(_HOOKED):
                bar.installEventFilter(self)
                bar.setProperty(_HOOKED, True)

    def _scope_for(self, widget) -> "AreaKeeper | None":
        parent = widget.parentWidget() if widget is not None else None
        for k in self._keepers.values():
            if _alive(k) and k.area is parent:
                return k
        return None

    def eventFilter(self, obj, ev):  # noqa: N802
        t = ev.type()
        if t not in _GESTURE_EVENTS or not self.ready or in_programmatic():
            return False
        if t == QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
            k = self._scope_for(obj)
            if k is not None:
                if isinstance(obj, QTabBar):
                    self._begin({"tabs": k.scope_id,
                                 **({"structure": k.scope_id} if self._edit else {})})
                elif isinstance(obj, QDockWidget) and self._edit:
                    self._begin({"structure": k.scope_id})
        elif t in (QEvent.Type.Wheel, QEvent.Type.KeyPress) and isinstance(obj, QTabBar):
            # the wheel over a tab bar (Linux, Windows) and the arrow keys on a focused
            # one switch the front tab without a press: the user's act all the same,
            # taken (like a click) once the tab bar has handled it
            k = self._scope_for(obj)
            if k is not None:
                self._begin({"tabs": k.scope_id})
        return False

    def _area_pressed(self, keeper: AreaKeeper, pos: QPoint) -> None:
        """A press on the area itself (on no child widget): on a separator when it
        lies in the gap between two children of a split (the innermost one at a
        junction), or between two dock areas."""
        if not self.ready or in_programmatic() or keeper.area.childAt(pos) is not None:
            return
        hit = self._hit(keeper, pos)
        if hit is not None:
            self._begin({"separator": (keeper.scope_id, hit)})

    def _hit(self, keeper: AreaKeeper, pos: QPoint):
        rects = node_rects(keeper.area, keeper.scope)
        x, y = pos.x(), pos.y()
        hits = []

        def gap(lo_r: QRect, hi_r: QRect, axis: str, cross: QRect) -> bool:
            if axis == "h":
                return (lo_r.right() - 1 <= x <= hi_r.left() + 1
                        and cross.top() <= y <= cross.bottom())
            return (lo_r.bottom() - 1 <= y <= hi_r.top() + 1
                    and cross.left() <= x <= cross.right())

        def walk(node):
            if "split" not in node:
                return
            box = rects.get(id(node))
            found = [rects.get(id(c)) for c in node["items"]]
            rs: list[QRect] = [r for r in found if r is not None]
            if box is not None and len(rs) == len(found):
                for a, b in pairwise(rs):
                    if gap(a, b, node["split"], box):
                        hits.append(("split", node["split"],
                                     [A.leaves(c) for c in node["items"]]))
            for c in node["items"]:
                walk(c)
        areas = keeper.scope.get("areas") or {}
        for a in areas.values():
            walk(a["node"])
        if hits:                                 # at a junction the innermost split's,
            return hits[-1]                      # as Qt's own findSeparator decides
        found = {n: rects.get(id(a["node"])) for n, a in areas.items()}
        boxes: dict[str, QRect] = {n: r for n, r in found.items() if r is not None}
        if len(areas) < 2 or len(boxes) != len(areas):
            return None
        # the rows top, middle (left and right side by side) and bottom, stacked:
        # a gap between two rows, or between left and right inside the middle row
        mid = [boxes[n] for n in ("left", "right") if n in boxes]
        rows = [(n, r) for n, r in (("top", boxes.get("top")),
                                    ("mid", self._union(mid) if mid else None),
                                    ("bottom", boxes.get("bottom"))) if r is not None]
        full = self._union(list(boxes.values()))
        for (n1, r1), (n2, r2) in pairwise(rows):
            if gap(r1, r2, "v", full):
                return ("areas", n1, n2)
        if "left" in boxes and "right" in boxes:
            box = boxes["left"].united(boxes["right"])
            if gap(boxes["left"], boxes["right"], "h", box):
                return ("areas", "left", "right")
        return None

    @staticmethod
    def _union(rects: list) -> QRect:
        r = rects[0]
        for g in rects[1:]:
            r = r.united(g)
        return r

    def _begin(self, what: dict) -> None:
        for key, val in what.items():
            if key == "separator":
                self._gesture["separator"] = val
            else:
                self._gesture.setdefault(key, set()).add(val)
        if not self._mouse.isActive():
            self._mouse.start()

    def _poll_mouse(self) -> None:
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            return
        self._mouse.stop()
        QTimer.singleShot(0, self, self._finish)

    def _finish(self) -> None:
        """The mouse is up: take what the gesture changed, and only that."""
        g, self._gesture = self._gesture, {}
        if not self.ready or not g:
            return
        changed = False
        sep = g.get("separator")
        if sep is not None:
            changed |= self._take_separator(*sep)
        for sid in g.get("structure", ()):
            k = self._keepers.get(sid)
            if k is not None:
                changed |= self._merge_measured(sid, k)
        for sid in g.get("tabs", ()):
            k = self._keepers.get(sid)
            if k is not None:
                changed |= self._take_tabs(sid, k)
        for k in self._keepers.values():
            self._hook_area(k)
        if changed:
            self._sync_keepers()
            self.size_all()
            self.changed.emit()

    def _take_separator(self, sid: str, hit) -> bool:
        k = self._keepers.get(sid)
        if k is None:
            return False
        measured = measure(k.area, k.scope)
        if hit[0] == "areas":
            sizes = _area_pair_sizes(k.scope, measured, hit[1], hit[2])
            if sizes is None:
                return False
            now = {n: a["size"] for n, a in (k.scope.get("areas") or {}).items()}
            extent = max(1, k.area.width() if hit[1] == "left" else k.area.height())
            if all(abs(sizes[n] - now.get(n, 0)) * extent < CLICK_PX for n in sizes):
                return False                     # a click, not a drag
            return A.set_area_sizes(self._tree, sid, sizes)
        _kind, direction, children = hit
        members = frozenset(p for c in children for p in c)
        rects = node_rects(k.area, k.scope)
        for a, b in zip((measured.get("areas") or {}).values(),
                        (k.scope.get("areas") or {}).values(), strict=False):
            node = A.find_split(a["node"], direction, members)
            want = A.find_split(b["node"], direction, members)
            if node is None or want is None:
                continue
            box = rects.get(id(want))
            extent = (box.width() if direction == "h" else box.height()) if box else 1
            if all(abs(x - y) * extent < CLICK_PX
                   for x, y in zip(node["sizes"], want["sizes"], strict=False)):
                return False                     # a click, not a drag: nothing moved
            return A.set_split_sizes(self._tree, sid, direction, children,
                                     node["sizes"])
        return False

    def _take_tabs(self, sid: str, k: AreaKeeper) -> bool:
        measured = capture(k.area)
        if measured is None:
            return False
        changed = False

        def walk(node):
            nonlocal changed
            if "tabs" in node:
                before = json_of(self._tree)
                if A.set_tabs(self._tree, sid, node["tabs"], node.get("current")):
                    changed |= json_of(self._tree) != before
            for c in node.get("items", ()):
                walk(c)
        for a in (measured.get("areas") or {}).values():
            walk(a["node"])
        return changed

    def _merge_measured(self, sid: str, k: AreaKeeper) -> bool:
        if not _alive(k):
            return False
        measured = capture(k.area)
        if measured is None or not measured.get("areas"):
            return False                         # never empties the intent
        whole = A.empty_tree()
        if sid:
            whole["groups"][sid] = measured
        else:
            whole["areas"] = measured["areas"]
        if not sid or sid in (self._tree.get("groups") or {}):
            return A.merge_structure(self._tree, whole, sid)
        self._tree.setdefault("groups", {})[sid] = measured
        return True


def _area_pair_sizes(scope: dict, measured: dict, a: str, b: str) -> "dict | None":
    """The area sizes after a drag of the separator between ``a`` and ``b`` (two
    rows: "top", "mid", "bottom"; or "left" and "right"): the two take the measured
    ratio between them within the share they had together, and every other area
    keeps its intended size, so a clamp elsewhere is never written into the intent
    (DESIGN §8.5.3). None when the measure has no extent for the two."""
    want = {n: x["size"] for n, x in (scope.get("areas") or {}).items()}
    got = {n: x["size"] for n, x in (measured.get("areas") or {}).items()}
    if set(want) != set(got):
        return None

    def share(sizes, row):                       # a row's share of the height
        if row == "mid":
            return max(0.0, 1.0 - sum(sizes.get(n, 0.0) for n in ("top", "bottom")))
        return sizes.get(row, 0.0)
    if (a, b) == ("left", "right"):
        joint, ma, mb = want["left"] + want["right"], got["left"], got["right"]
    else:
        joint = share(want, a) + share(want, b)
        ma, mb = share(got, a), share(got, b)
    if ma + mb <= 0:
        return None
    new_a = joint * ma / (ma + mb)
    out = dict(want)
    for row, val in ((a, new_a), (b, joint - new_a)):
        if row != "mid":                         # the middle row is what is left
            out[row] = max(0.0, val)
    return out


def json_of(tree: dict) -> str:
    import json
    return json.dumps(tree, sort_keys=True)


def _alive(obj) -> bool:
    import shiboken6
    return obj is not None and shiboken6.isValid(obj)
