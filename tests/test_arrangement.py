"""The arrangement engine on the real MainWindow (DESIGN §8.5.3, §8.5.11, PR 14a).

Sizes at three window sizes, the first frame painted after a resize and after a
restart, restarts through the real _restore_and_enable_autosave (a saved geometry
that is not the constructor's, and maximised), gestures sent as real mouse events,
bug a (a group's inner split) through the decoder's fallback, and the per-machine
store's migration rules.

The offscreen screen is 800x800 and a restored geometry is fitted to it, so the
restart tests run a 780x740 window (or maximised) with the side docks hidden; the
size tests resize a shown window directly, which may exceed the screen.
"""

import json
import os
import time

import pytest

pytest.importorskip("qtpy")

from ferrodac.core import arrangement as A  # noqa: E402

pytestmark = pytest.mark.ui

S1 = {"areas": {"top": {"size": 1.0, "node": {
    "split": "h", "sizes": [0.35, 0.65], "items": [
        {"split": "v", "sizes": [0.6, 0.4], "items": [
            {"panel": "Pressure"},
            {"tabs": ["N1", "Gauge", "N2"], "current": "Gauge"}]},
        {"split": "v", "sizes": [0.55, 0.45], "items": [
            {"panel": "Temperature"},
            {"split": "h", "sizes": [0.6, 0.4], "items": [
                {"panel": "Turbo"}, {"panel": "N3"}]}]}]}}},
    "groups": {"Turbo": {"areas": {"top": {"size": 1.0, "node": {
        "split": "h", "sizes": [0.25, 0.75], "items": [
            {"panel": "Speed"}, {"panel": "Current"}]}}}}}}
S1_PANELS = [("chart", "Pressure", None), ("chart", "Temperature", None),
             ("numeric", "N1", None), ("gauge", "Gauge", None), ("numeric", "N2", None),
             ("group", "Turbo", None), ("numeric", "N3", None),
             ("chart", "Speed", "Turbo"), ("chart", "Current", "Turbo")]
SIDE_DOCKS_KEPT = ("LogDock", "PlayerDock")


def _pump(qapp, ms=60, cond=None):
    end = time.time() + ms / 1000
    while time.time() < end:
        qapp.processEvents()
        if cond is not None and cond():
            break
        time.sleep(0.003)
    qapp.processEvents()


def _start(qapp, make_window, size, app_dir=None, pos=(10, 30), side=True):
    w = make_window(app_dir=app_dir)
    w.resize(*size)
    w.move(*pos)
    w.show()
    _pump(qapp, 5000, lambda: w._autosave_on)
    assert w._autosave_on
    if not side:
        for d in w._outer_docks():
            if d.objectName() not in SIDE_DOCKS_KEPT:
                d.hide()
    _pump(qapp, 100)
    return w


def _restart(qapp, make_window, app_dir, spy=None):
    """The entry point's order: construct, show(), the restore runs on the first
    event-loop turn (_init_session_persistence → _restore_and_enable_autosave)."""
    w = make_window(app_dir=app_dir)
    if spy is not None:
        spy.window = w
        qapp.installEventFilter(spy)
    try:
        w.show()
        _pump(qapp, 5000, lambda: w._autosave_on)
        _pump(qapp, 200)
    finally:
        if spy is not None:
            qapp.removeEventFilter(spy)
    return w


def _resolve(node, ids):
    if "panel" in node:
        return {"panel": ids[node["panel"]]}
    if "tabs" in node:
        return {"tabs": [ids[t] for t in node["tabs"]], "current": ids[node["current"]]}
    return {"split": node["split"], "sizes": list(node["sizes"]),
            "items": [_resolve(c, ids) for c in node["items"]]}


def _build(qapp, w, intent=S1, panels=S1_PANELS, same=None):
    """A dashboard of ``panels`` arranged as ``intent`` (by title) — this bench's
    arrangement, as an open applies it. Returns ({title: id}, the canonical tree).
    ``same``: the ids of a dashboard built before, for the same one again."""
    d = w.dashboard
    d.import_layout({})
    ids = {}
    for kind, title, group in panels:
        ids[title] = d.add_panel(kind, pid=(same or {}).get(title), title=title,
                                 group=ids.get(group) if group else None)
    tree = {"format": 1,
            "areas": {a: {"size": x["size"], "node": _resolve(x["node"], ids)}
                      for a, x in intent["areas"].items()},
            "groups": {ids[g]: {"areas": {a: {"size": x["size"],
                                              "node": _resolve(x["node"], ids)}
                                          for a, x in gt["areas"].items()}}
                       for g, gt in intent.get("groups", {}).items()}}
    w._arranger.apply(tree)
    w._arranger.first_pass()
    _pump(qapp, 200)
    return ids, A.canonical(tree)


def _areas(w):
    """{scope id: area} — the workspace ("") and each group box's inner area."""
    out = {"": w.workspace}
    for p in w.dashboard.panels():
        if p.kind == "group":
            out[p.panel_id] = p.area
    return out


def _split_errors(w, want):
    """[(where, points off, extent px, clamped)] for every split of ``want`` as the
    widgets show it now. ``clamped``: a dock of the split sits at its minimum size
    along the split's axis."""
    from ferrodac.ui import arrangement as UA
    out = []
    for sid, area in _areas(w).items():
        scope = want if not sid else (want.get("groups") or {}).get(sid)
        if not scope:
            continue
        rects = UA.node_rects(area, scope)
        docks = area.panel_docks()

        def at_min(pid, axis, docks=docks):
            d = docks[pid]
            g = d.geometry()                     # parked behind a tab (Qt moves it
            if d.isHidden() or g.x() < 0 or g.y() < 0:   # off the area): not laid out
                return False
            m = d.minimumSizeHint().expandedTo(d.minimumSize())
            return d.width() <= m.width() if axis == "h" else d.height() <= m.height()

        def walk(node, where, rects=rects, at_min=at_min):
            if "split" not in node:
                return
            ext = [rects[id(c)].width() if node["split"] == "h" else rects[id(c)].height()
                   for c in node["items"]]
            tot = sum(ext)
            pp = max(abs(100.0 * e / tot - 100.0 * s) for e, s in
                     zip(ext, node["sizes"], strict=True))
            clamped = any(at_min(p, node["split"]) for p in A.leaves(node))
            out.append((where, pp, tot, clamped))
            for i, c in enumerate(node["items"]):
                walk(c, f"{where}/{i}")
        for name, a in (scope.get("areas") or {}).items():
            walk(a["node"], f"{sid}:{name}")
    return out


def _off(errs):
    """The splits off by more than 0.1 point and more than one pixel, not clamped."""
    return [e for e in errs if not e[3] and e[1] > max(0.1, 100.0 / e[2])]


def _rects(w):
    out = {}
    for area in _areas(w).values():
        for pid, d in area.panel_docks().items():
            g = d.geometry()
            if d.isVisible() and g.x() >= 0 and g.y() >= 0:
                out[pid] = g.getRect()
    return out


def _fronts(w):
    from qtpy.QtWidgets import QTabBar
    return sorted(bar.tabText(bar.currentIndex()) for area in _areas(w).values()
                  for bar in area.findChildren(QTabBar)
                  if bar.parent() is area and bar.isVisible() and bar.count() > 1)


def _drag(qapp, w, area, x, y, dx, dy=0, steps=6):
    """A real mouse drag, sent through the window like a real click (the press
    reaches the area under the cursor); waits until the gesture is taken."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    win = w.windowHandle()
    p = area.mapTo(w, QPoint(x, y))
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
    for i in range(1, steps + 1):
        QTest.mouseMove(win, QPoint(p.x() + dx * i // steps, p.y() + dy * i // steps))
        _pump(qapp, 20)
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(p.x() + dx, p.y() + dy))
    _pump(qapp, 3000, lambda: not w._arranger.busy)  # the gesture is taken
    _pump(qapp, 50)


def _gap_right_of(area, pid):
    g = area.panel_docks()[pid].geometry()
    return g.x() + g.width() + 2, g.y() + g.height() // 2


class _FirstPaint:
    """An application event filter: what the workspace showed at its first Paint
    (after ``arm()``): ``probe(window)``'s result."""

    def __init__(self, probe):
        from qtpy.QtCore import QEvent, QObject
        from qtpy.QtWidgets import QWidget
        outer = self
        self.window, self.seen, self.armed = None, [], True

        class Filter(QObject):
            def eventFilter(self, obj, ev):  # noqa: N802
                w = outer.window
                if (outer.armed and w is not None and ev.type() == QEvent.Type.Paint
                        and isinstance(obj, QWidget)
                        and (obj is w.workspace or w.workspace.isAncestorOf(obj))):
                    outer.armed = False
                    outer.seen.append(probe(w))
                return False
        self.filter = Filter()

    def arm(self):
        self.armed = True


def _spy_install(qapp, spy):
    qapp.installEventFilter(spy.filter)


# -- sizes and the first frame -------------------------------------------------------

def test_the_arrangement_holds_its_fractions_at_any_window_size(qapp, make_window):
    """Captured at 1600x1000 and applied at 1280x720, 1600x1000 and 2560x1440, in any
    order: every split within 0.1 point (or one pixel) of the intent wherever nothing
    is clamped. A clamp at the small size is flagged, and the proportion comes back
    once the window grows. A resize never changes the intent. 1.4.2's Qt fit drifted
    2-5 points with one area."""
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    seen_clamp = False
    for size in [(1280, 720), (1600, 1000), (2560, 1440), (1280, 720), (2560, 1440),
                 (1600, 1000)]:
        w.resize(*size)
        _pump(qapp, 150)
        errs = _split_errors(w, intent)
        assert _off(errs) == [], (size, _off(errs))
        seen_clamp |= any(e[3] for e in errs)
    assert seen_clamp                                  # 1280x720 clamps a group chart
    assert all(e[1] <= max(0.1, 100.0 / e[2]) for e in _split_errors(w, intent))
    assert A.max_error(intent, w._arranger.tree(), front=True) == 0.0


def test_the_first_frame_after_a_resize_is_already_right(qapp, make_window):
    """The Keeper sizes every cell in the area's own Resize event and activates the
    layout, so the first Paint after a resize shows the intended fractions — not Qt's
    own fit for one frame (a zero-timer painted 10-23 points off with four areas)."""
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    spy = _FirstPaint(lambda win: _off(_split_errors(win, intent)))
    spy.window = w
    _spy_install(qapp, spy)
    try:
        for size in [(1280, 720), (2560, 1440), (2000, 1200), (1600, 1000)]:
            spy.arm()
            w.resize(*size)
            _pump(qapp, 150)
            assert not spy.armed, size                 # a frame was painted
            assert spy.seen[-1] == [], (size, spy.seen[-1])
    finally:
        qapp.removeEventFilter(spy.filter)


def test_four_areas_hold_their_shares(qapp, make_window):
    """Top, left, right and bottom dock areas keep their shares and inner splits at
    every size (1.4.2's fit drifted 10-23 points)."""
    four = {"areas": {
        "top": {"size": 0.45, "node": {"split": "h", "sizes": [0.3, 0.7],
                                       "items": [{"panel": "C1"}, {"panel": "C2"}]}},
        "left": {"size": 0.3, "node": {"panel": "Left"}},
        "right": {"size": 0.7, "node": {"split": "v", "sizes": [0.4, 0.6],
                                        "items": [{"panel": "R1"}, {"panel": "R2"}]}},
        "bottom": {"size": 0.2, "node": {"panel": "Strip"}}}, "groups": {}}
    panels = [("chart", t, None) for t in ("C1", "C2", "Left", "R1", "R2", "Strip")]
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w, four, panels)
    for size in [(2560, 1440), (1600, 1000), (2000, 1100)]:
        w.resize(*size)
        _pump(qapp, 150)
        assert _off(_split_errors(w, intent)) == [], size
        got = A.empty_tree()
        from ferrodac.ui import arrangement as UA
        got["areas"] = UA.measure(w.workspace, intent)["areas"]
        for name, a in intent["areas"].items():
            assert abs(got["areas"][name]["size"] - a["size"]) * 100 <= 0.5, (size, name)


def test_front_tabs_built_before_the_window_is_shown_come_up_in_front(qapp, make_window):
    """A tree built before show() (the fresh open in the constructor): raise_() does
    nothing before the area's tab bar exists, so the front tabs wait on a one-shot
    list for the first size pass with the area laid out and shown (in review every
    stack came up on its first tab)."""
    w = make_window()
    tabbed = json.loads(json.dumps(S1))
    tabbed["groups"]["Turbo"]["areas"]["top"]["node"] = {
        "tabs": ["Speed", "Current"], "current": "Current"}
    ids, intent = _build(qapp, w, tabbed)
    assert not w.isVisible()
    w.resize(1400, 900)
    w.show()
    _pump(qapp, 300)
    assert sorted(_fronts(w)) == ["Current", "Gauge"]
    assert _off(_split_errors(w, intent)) == []


# -- restarts ------------------------------------------------------------------------

@pytest.mark.parametrize("maximised", [False, True])
def test_five_restarts_bring_the_arrangement_back_exactly(
        qapp, make_window, tmp_path, maximised):
    """Through the real _restore_and_enable_autosave, with a saved geometry that is
    not the constructor's 1320x840 (and once maximised): five restarts give the same
    intent (0.00) and the same pixels, the group's inner split included (bug a lost
    it at every restart: 25.07 points), and the first frame painted already shows
    the intended cells at the size the window has then."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    if maximised:
        w.showMaximized()
        _pump(qapp, 200)
    ids, intent = _build(qapp, w)
    rects, fronts = _rects(w), _fronts(w)
    assert fronts == ["Gauge"]
    assert _off(_split_errors(w, intent)) == []
    w.close()
    for _ in range(5):
        spy = _FirstPaint(lambda win: (win.workspace.size().toTuple(),
                                       _off(_split_errors(win, intent))))
        w2 = make_window(app_dir=app_dir)
        spy.window = w2
        _spy_install(qapp, spy)
        try:
            w2.show()
            _pump(qapp, 5000, lambda w2=w2: w2._autosave_on)
            _pump(qapp, 200)
        finally:
            qapp.removeEventFilter(spy.filter)
        assert w2.isMaximized() == maximised
        if not maximised:
            assert w2.size().toTuple() == (780, 740)
        assert A.max_error(intent, w2._arranger.tree(), front=True) == 0.0
        assert _rects(w2) == rects and _fronts(w2) == fronts
        assert spy.seen and spy.seen[0][1] == [], spy.seen
        w2.close()


def test_a_restart_keeps_a_group_behind_a_tab_and_survives_resizes(
        qapp, make_window, tmp_path):
    """A group in a tab stack, behind another tab, has its inner split when it is
    raised after a restart (a one-shot apply gave 20 points), and a sequence of
    resizes after the restart leaves no drift."""
    tabbed = json.loads(json.dumps(S1))
    right = tabbed["areas"]["top"]["node"]["items"][1]
    right["items"][1] = {"tabs": ["N3", "Turbo"], "current": "N3"}
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w, tabbed)
    rects = _rects(w)
    w.close()
    w2 = _restart(qapp, make_window, app_dir)
    assert _rects(w2) == rects and sorted(_fronts(w2)) == ["Gauge", "N3"]
    for size in [(700, 600), (790, 760), (650, 700), (780, 740)]:
        w2.resize(*size)
        _pump(qapp, 120)
    assert _rects(w2) == rects                         # no drift
    w2.workspace.panel_docks()[ids["Turbo"]].raise_()
    _pump(qapp, 200)
    errs = [e for e in _split_errors(w2, intent) if e[0].startswith(ids["Turbo"])]
    assert errs and _off(errs) == [], errs
    assert A.max_error(intent, w2._arranger.tree()) == 0.0


def test_a_removed_and_an_added_panel_survive_a_restart(qapp, make_window, tmp_path):
    """A panel removed: its siblings share its room (prune). A panel added: it goes
    to the right of the top area with at most a quarter (place extras). Neither is
    measured, and both come back after a restart."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    w.dashboard.remove_panel(ids["N3"])
    new = w.dashboard.add_panel("numeric", title="New")
    _pump(qapp, 200)
    tree = w._arranger.tree()
    rows = w._arranger.panel_rows()
    assert tree == A.fit(intent, rows)
    root = tree["areas"]["top"]["node"]
    assert root["sizes"] == [0.2625, 0.4875, 0.25] and root["items"][2] == {"panel": new}
    assert root["items"][1] == {"split": "v", "sizes": [0.55, 0.45], "items": [
        {"panel": ids["Temperature"]}, {"panel": ids["Turbo"]}]}
    rects = _rects(w)
    w.close()
    w2 = _restart(qapp, make_window, app_dir)
    assert w2._arranger.tree() == tree and _rects(w2) == rects


# -- gestures ------------------------------------------------------------------------

def test_a_separator_drag_changes_only_that_split_and_is_saved(qapp, make_window, tmp_path):
    """A real drag of the root separator takes that split's measured fractions; every
    other split, the group's included, keeps its intent (Qt re-fits nested splits
    during a drag; they are put back). The save of this bench's record is
    scheduled."""
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    w._autosave_timer.stop()
    x, y = _gap_right_of(w.workspace, ids["Pressure"])
    _drag(qapp, w, w.workspace, x, y, 0)               # a click: nothing moves
    assert w._arranger.tree() == intent and not w._arrangement_timer.isActive()
    _drag(qapp, w, w.workspace, x, y, 120)
    after = w._arranger.tree()
    moved = {where: pp for where, kind, pp in A.errors(intent, after) if pp}
    assert list(moved) == ["top"] and moved["top"] > 5
    assert w._arrangement_timer.isActive() and not w._autosave_timer.isActive()
    assert _off(_split_errors(w, after)) == []
    w.resize(1300, 900)                                # kept through a resize
    _pump(qapp, 150)
    assert w._arranger.tree() == after
    ga = w.dashboard.panel(ids["Turbo"]).area           # a group's inner separator
    x, y = _gap_right_of(ga, ids["Speed"])
    _drag(qapp, w, ga, x, y, 40)
    inner = {where for where, kind, pp in A.errors(after, w._arranger.tree()) if pp}
    assert inner == {f"{ids['Turbo']}:top"}


def test_a_drag_out_and_back_with_a_clamp_on_the_way_leaves_the_intent(
        qapp, make_window):
    """Dragging the root separator far enough clamps a nested split; Qt's measured
    clamp is never written into it (only the dragged split is taken), so dragging back
    leaves the arrangement as it started (within the 0.5 point tolerance; the nested
    splits exactly)."""
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    x, y = _gap_right_of(w.workspace, ids["Pressure"])
    _drag(qapp, w, w.workspace, x, y, 330)
    from ferrodac.ui import arrangement as UA
    assert UA.clamped(w.dashboard.panel(ids["Turbo"]).area) or UA.clamped(w.workspace)
    x2, y2 = _gap_right_of(w.workspace, ids["Pressure"])
    _drag(qapp, w, w.workspace, x2, y2, x - x2)
    back = w._arranger.tree()
    assert A.diff(intent, back) == []
    assert {where for where, kind, pp in A.errors(intent, back) if pp} <= {"top"}
    w.resize(2000, 1200)
    _pump(qapp, 150)
    assert _off(_split_errors(w, back)) == []


def test_code_that_moves_docks_is_not_a_gesture(qapp, make_window):
    """resizeDocks, a content change, a rebuild and the stray re-dock are
    programmatic: the intent changes only by prune and place extras, never by
    measuring, and the next resize puts the screen back to it."""
    from qtpy.QtCore import Qt
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    ws, d = w.workspace, w.dashboard
    docks = ws.panel_docks()
    ws.resizeDocks([docks[ids["Pressure"]], docks[ids["Temperature"]]], [200, 760],
                   Qt.Orientation.Horizontal)
    _pump(qapp, 100)
    assert w._arranger.tree() == intent and not w._arrangement_timer.isActive()
    w.resize(1601, 1000)
    _pump(qapp, 100)
    assert _off(_split_errors(w, intent)) == []
    w.edit_action.setChecked(True)                    # Edit layout on throughout
    _pump(qapp, 50)
    c = d.add_panel("chart", title="Added")
    _pump(qapp, 100)
    assert w._arranger.tree() == A.fit(intent, w._arranger.panel_rows())
    fitted = w._arranger.tree()
    d.move_panel(c, ids["Turbo"])                     # Place in ▸ Turbo
    _pump(qapp, 100)
    assert w._arranger.tree() == A.fit(fitted, w._arranger.panel_rows())
    placed = w._arranger.tree()
    assert placed["groups"][ids["Turbo"]]["areas"]["top"]["node"]["sizes"] == [
        0.1875, 0.5625, 0.25]
    w._arranger.rebuild()
    _pump(qapp, 100)
    assert w._arranger.tree() == placed
    stray = ws.panel_docks()[ids["Temperature"]]
    stray.setFloating(True)                           # a drag that lost its mouse grab
    _pump(qapp, 50)
    w._redock_strays("test")
    _pump(qapp, 150)
    assert not stray.isFloating() and w._arranger.tree() == placed
    w.edit_action.setChecked(False)
    _pump(qapp, 100)
    assert w._arranger.tree() == placed
    assert _off(_split_errors(w, placed)) == []


def test_a_tab_click_changes_only_the_front_tab(qapp, make_window):
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QTabBar
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    bar = [b for b in w.workspace.findChildren(QTabBar) if b.isVisible() and b.count() == 3][0]
    assert bar.tabText(bar.currentIndex()) == "Gauge"
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     bar.tabRect(2).center())
    _pump(qapp, 200)
    after = w._arranger.tree()
    assert [k for _w, k, pp in A.errors(intent, after) if pp is None] == ["front tab"]
    assert A.fronts(after)[ids["N1"]] == ids["N2"] and A.diff(intent, after) == []
    assert w._arrangement_timer.isActive()


def test_a_tab_dragged_along_its_bar_changes_that_stack_only(qapp, make_window):
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QTabBar
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    bar = [b for b in w.workspace.findChildren(QTabBar) if b.isVisible() and b.count() == 3][0]
    a, b = bar.tabRect(0).center(), bar.tabRect(2).center()
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, a)
    for i in range(1, 11):
        QTest.mouseMove(bar, QPoint(a.x() + (b.x() + 10 - a.x()) * i // 10, a.y()))
        _pump(qapp, 20)
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(b.x() + 10, a.y()))
    _pump(qapp, 250)
    after = w._arranger.tree()
    stack = after["areas"]["top"]["node"]["items"][0]["items"][1]
    assert stack["tabs"] == [ids["Gauge"], ids["N2"], ids["N1"]]
    assert [k for _w, k, pp in A.errors(intent, after) if pp is None] == ["tab order"]
    assert all(not pp for _w, k, pp in A.errors(intent, after) if pp is not None)


def test_a_dock_moved_in_edit_layout_replaces_only_the_changed_subtree(qapp, make_window):
    """In Edit layout a press on a dock's title bar starts a gesture; at the mouse-up
    the structure Qt now has replaces the smallest subtree that changed, and every
    fraction outside it is kept."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    w = _start(qapp, make_window, (1600, 1000))
    ids, intent = _build(qapp, w)
    w.edit_action.setChecked(True)
    _pump(qapp, 100)
    ws = w.workspace
    docks = ws.panel_docks()
    title = docks[ids["N3"]]
    win = w.windowHandle()
    at = title.mapTo(w, QPoint(title.width() // 2, 6))
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    ws.tabifyDockWidget(docks[ids["Turbo"]], docks[ids["N3"]])   # where it was dropped
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    _pump(qapp, 300)
    after = w._arranger.tree()
    right = after["areas"]["top"]["node"]["items"][1]
    assert right["sizes"] == [0.55, 0.45]              # kept
    assert set(right["items"][1]["tabs"]) == {ids["Turbo"], ids["N3"]}
    assert after["areas"]["top"]["node"]["sizes"] == [0.35, 0.65]
    assert after["groups"] == intent["groups"]
    w.edit_action.setChecked(False)
    _pump(qapp, 100)
    assert w._arranger.tree() == after


def test_the_guard_marks_code_that_moves_docks(qapp):
    from ferrodac.ui import arrangement as UA
    assert not UA.in_programmatic()
    with UA.programmatic():
        assert UA.in_programmatic()
        with UA.programmatic():
            pass
        assert UA.in_programmatic()
    assert not UA.in_programmatic()
    with pytest.raises(ValueError), UA.programmatic():
        raise ValueError("a failed build")
    assert not UA.in_programmatic()


# -- bug a, the decoder's fallback, migration ----------------------------------------

def test_the_decoder_fallback_restores_the_blob_with_the_group_split(
        qapp, make_window, tmp_path, monkeypatch, caplog):
    """When a blob cannot be decoded, 1.4.2's restore runs once — the group blobs
    applied after the outer arrangement has its final size and before the window
    paints (bug a: 1.4.2 applied them at 100x30 and a 25/75 split came back even) —
    and what it shows becomes this bench's arrangement."""
    import logging
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    rects = _rects(w)
    w.close()
    for name in os.listdir(app_dir / "arrangements"):
        os.remove(app_dir / "arrangements" / name)    # no record: the blob is read

    def refuse(data):
        raise A.BlobError("a Qt state this build does not read")
    monkeypatch.setattr(A, "tree_from_session", refuse)
    caplog.set_level(logging.WARNING, logger="ferrodac")
    w2 = _restart(qapp, make_window, app_dir)
    assert any("could not be read" in r.getMessage() for r in caplog.records)
    got = _rects(w2)
    for pid in (ids["Speed"], ids["Current"]):         # the group's inner split
        assert all(abs(u - v) <= 1 for u, v in zip(got[pid], rects[pid], strict=True)), pid
    assert A.diff(intent, w2._arranger.tree()) == []   # adopted as this bench's


def test_the_first_run_after_the_upgrade_changes_nothing_on_screen(
        qapp, make_window, tmp_path):
    """No store yet (a working.json 1.4.2 wrote): the arrangement is decoded from its
    blobs, so the screen shows what 1.4.2 showed, and the first autosave writes this
    bench's record in <app data dir>/arrangements/, outside the project."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    rects = _rects(w)
    pid = w._project_mgr.active.id
    project = w._project_mgr.active.path
    w.close()
    store = app_dir / "arrangements" / f"{pid}.json"
    assert store.exists()
    store.unlink()
    w2 = _restart(qapp, make_window, app_dir)
    got = _rects(w2)
    assert got.keys() == rects.keys()
    assert all(abs(u - v) <= 1 for k in rects for u, v in zip(got[k], rects[k], strict=True))
    assert A.diff(intent, w2._arranger.tree()) == []
    w2._do_autosave()
    rec = json.loads(store.read_text(encoding="utf-8"))
    assert rec["working_sig"] and A.diff(intent, rec["unbound"]["local"]) == []
    found = [f for _r, _d, files in os.walk(project) for f in files if "arrangement" in f]
    assert found == []


def test_an_older_version_rearranging_working_json_wins_over_the_record(
        qapp, make_window, tmp_path):
    """Rolled back to 1.4.2 and upgraded again: the blob in working.json is no longer
    the one written with the record (working_sig), so the arrangement 1.4.2 left is
    shown, not the older record. The record is not lost: it is kept as ``before``
    ("older version") through the next save and the next restart — 1.4.2 rewrites
    the blob at every start (its restore drifts the splits and evens a group's),
    so even a start with no change of the user's counts as one."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    p = w._project_mgr.active
    w.close()
    other = json.loads(json.dumps(S1))
    other["areas"]["top"]["node"]["sizes"] = [0.6, 0.4]   # what 1.4.2 arranged
    w1 = _start(qapp, make_window, (780, 740), tmp_path / "older", side=False)
    _ids2, older = _build(qapp, w1, other, same=ids)
    blob = w1._b64(w1.workspace.saveState())
    w1.close()
    data = json.loads(open(p.working_path, encoding="utf-8").read())
    data["dock"]["workspace"] = blob                  # 1.4.2's own write of working.json
    with open(p.working_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    w2 = _restart(qapp, make_window, app_dir)
    shown = w2._arranger.tree()["areas"]["top"]["node"]["sizes"]
    assert abs(shown[0] - 0.6) < 0.01, shown
    w2.close()
    rec = json.loads((app_dir / "arrangements" / f"{p.id}.json").read_text("utf-8"))
    assert abs(rec["unbound"]["local"]["areas"]["top"]["node"]["sizes"][0] - 0.6) < 0.01
    assert rec["unbound"]["before"]["why"] == "older version"
    assert A.diff(intent, rec["unbound"]["before"]["tree"]) == []
    w3 = _restart(qapp, make_window, app_dir)          # the record matches again
    assert abs(w3._arranger.tree()["areas"]["top"]["node"]["sizes"][0] - 0.6) < 0.01
    w3.close()
    kept = A.ArrangementStore.load(str(app_dir / "arrangements" / f"{p.id}.json"))
    assert A.diff(intent, kept.before(A.UNBOUND)["tree"]) == []


def test_a_damaged_store_is_kept_aside_and_the_session_still_restores(
        qapp, make_window, tmp_path):
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    rects = _rects(w)
    pid = w._project_mgr.active.id
    w.close()
    store = app_dir / "arrangements" / f"{pid}.json"
    store.write_text("{ damaged", encoding="utf-8")
    w2 = _restart(qapp, make_window, app_dir)
    got = _rects(w2)
    assert all(abs(u - v) <= 1 for k in rects for u, v in zip(got[k], rects[k], strict=True))
    assert any(n.startswith(f"{pid}.json.corrupt-") for n in os.listdir(store.parent))


@pytest.mark.parametrize("written_by", ["1.4.3", "1.4.2"])
def test_a_fresh_open_shows_the_files_arrangement_with_its_group_split(
        qapp, make_window, tmp_path, written_by):
    """A project opened with no session of its own (a fresh clone, a first switch)
    shows its layout file's arrangement (PR 14b, DESIGN §8.5.4: its key, or, in a
    file 1.4.2 wrote, its blobs decoded) — 1.4.2 put every panel side by side — and
    a group box's inner arrangement is applied with the group at its final size:
    1.4.2 applied it at 100x30 and a 25/75 split came back even (bug a)."""
    w = _start(qapp, make_window, (780, 740), side=False)
    ids, intent = _build(qapp, w)
    gid = ids["Turbo"]
    other = w._project_mgr.track(str(tmp_path / "Other"), "Other")
    path = other.layout_path("Bench")
    w._write_session(path)
    if written_by == "1.4.2":                          # no key: the blobs are read
        _hand_edit(path, lambda d: d.pop("arrangement"))
    w._switch_project(other.id)
    _pump(qapp, 300)
    tree = w._arranger.tree()
    assert A.diff(intent, tree) == []
    errs = [e for e in _split_errors(w, tree) if e[0].startswith(gid)]
    assert errs and _off(errs) == [], errs


def test_a_fresh_start_still_slims_the_bottom_strip(qapp, make_window, tmp_path):
    """No window state to restore (no working.json): the Player/Log strip starts at
    the Log's modest height, as before."""
    w = make_window(app_dir=tmp_path / "fresh")
    if getattr(w, "player_dock", None) is None:
        pytest.skip("no Player dock (durable store unavailable)")
    w.show()
    _pump(qapp, 300)
    assert w.player_dock.height() <= w.log_panel.sizeHint().height() + 40


def _golden_cases():
    path = os.path.join(os.path.dirname(__file__), "data", "arrangement_golden.json")
    with open(path, encoding="utf-8") as fh:
        return {n: c for n, c in json.load(fh)["cases"].items() if "expect" in c}


@pytest.mark.parametrize("name", sorted(_golden_cases()))
def test_the_decoder_equals_qts_own_restore_of_each_golden_blob(qapp, name):
    """Qt restores each golden blob (1.4.2 files and generated ones) into a real
    WorkspaceArea of the size it was saved at; what Qt lays out is the decoded tree,
    to the pixel, the group's inner area included, wherever Qt holds no panel at its
    minimum size (a clamp: the minimum grows with the font, and GitHub's runners
    draw with DejaVu Sans, wider than the blobs' own; DESIGN §8.5.11): a split
    may differ only where a panel in it is held at its minimum. Set
    FERRODAC_GOLDEN_STRICT=1 to fail there too."""
    import base64
    import struct
    from qtpy.QtCore import QByteArray
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui import arrangement as UA
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    case = _golden_cases()[name]
    blob = case["session"]["dock"]["workspace"]
    raw = base64.b64decode(blob)
    count = struct.unpack(">i", raw[9:13])[0]
    size = struct.unpack(">ii", raw[17:25]) if count == 1 else (1000, 700)
    engine = Engine()
    area = WorkspaceArea()
    area.resize(*size)
    area.show()
    _pump(qapp, 30)
    dash = Dashboard(area, engine, DeviceManager([], engine=engine, registry=None))
    try:
        dash.import_layout(json.loads(json.dumps(case["session"]["layout"])))
        assert area.restoreState(QByteArray.fromBase64(blob.encode("ascii")))
        _pump(qapp, 150)                               # the group blobs follow (bug a)
        want = case["expect"]
        assert area.size().toTuple() == tuple(size)
        for sid, scope_area in [("", area)] + [
                (p.panel_id, p.area) for p in dash.panels() if p.kind == "group"]:
            scope = want if not sid else want["groups"][sid]
            rects = UA.node_rects(scope_area, scope)
            docks = UA.panel_docks(scope_area)
            skipped = []

            def leaves(node):
                if "panel" in node:
                    return {node["panel"]}
                if "tabs" in node:
                    return set(node["tabs"])
                return set().union(*(leaves(c) for c in node.get("items", ())))

            def held(pid, across, docks=docks):
                """Qt holds the panel at its minimum width (across) or height."""
                d = docks.get(pid)
                if d is None or d.isHidden():
                    return False
                m = d.minimumSizeHint().expandedTo(d.minimumSize())
                g = d.geometry()
                return g.width() <= m.width() if across else g.height() <= m.height()

            def walk(node, rects=rects, sid=sid, skipped=skipped):
                if "split" not in node:
                    return
                across = node["split"] == "h"
                ext = [rects[id(c)].width() if across else rects[id(c)].height()
                       for c in node["items"]]
                if any(abs(e - s * sum(ext)) > 1.0
                       for e, s in zip(ext, node["sizes"], strict=True)):
                    # only a clamp may make Qt differ: its minimum wins
                    assert any(held(pid, across) for pid in leaves(node)), (
                        name, sid, ext, node["sizes"])
                    skipped.append((ext, node["sizes"]))
                for c in node["items"]:
                    walk(c)
            for a in scope["areas"].values():
                walk(a["node"])
            measured = UA.capture(scope_area)              # Qt's state read back
            off = A.diff({"areas": scope["areas"]}, measured, 0.05)
            if off:                                        # (again: only a clamp)
                assert skipped or UA.clamped(scope_area), (name, sid, off)
                skipped.append(off)
            if skipped and os.environ.get("FERRODAC_GOLDEN_STRICT"):
                pytest.fail(f"{name} {sid!r}: Qt holds a panel at its minimum size, "
                            f"so these splits differ: {skipped}")
    finally:
        area.close()


# -- a hand-edited file never stops an open ------------------------------------------

def _hand_edit(path, edit):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    edit(data)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


@pytest.mark.parametrize("dock", ["oops", [1, 2], 5])
def test_a_session_whose_dock_is_not_an_object_opens_with_a_problem(
        qapp, make_window, tmp_path, dock):
    """open_session never raises: a file whose "dock" is not an object (a hand edit,
    a foreign tool) opens its panels and reports that the window arrangement could
    not be restored, as 1.4.2 did."""
    w = _start(qapp, make_window, (780, 740), side=False)
    ids, _intent = _build(qapp, w)
    path = str(tmp_path / "hand-edited.json")
    w._write_session(path)
    _hand_edit(path, lambda d: d.__setitem__("dock", dock))
    problems = w.open_session(path)
    assert any("arrangement" in p for p in problems), problems
    assert set(ids.values()) <= {p.panel_id for p in w.dashboard.panels()}


def test_a_layout_whose_panels_are_not_a_list_opens_with_a_problem(
        qapp, make_window, tmp_path):
    w = _start(qapp, make_window, (780, 740), side=False)
    _build(qapp, w)
    path = str(tmp_path / "hand-edited.json")
    w._write_session(path)
    _hand_edit(path, lambda d: d.__setitem__("layout", {"panels": 5}))
    problems = w.open_session(path)
    assert problems and any("import" in p for p in problems), problems


def test_switching_to_a_project_whose_only_layout_is_hand_edited_completes(
        qapp, make_window, tmp_path):
    """A local project whose one layout has "panels": 5: the switch finishes (the
    layout's problem is reported), it is not left half done."""
    w = _start(qapp, make_window, (780, 740), side=False)
    _build(qapp, w)
    other = w._project_mgr.track(str(tmp_path / "Other"), "Other")
    path = other.layout_path("Bench")
    w._write_session(path)
    _hand_edit(path, lambda d: d.__setitem__("layout", {"panels": 5}))
    w._switch_project(other.id)
    _pump(qapp, 100)
    assert w._project_mgr.active.id == other.id
    assert "Project: Other" in w.statusBar().currentMessage()


def test_the_window_comes_up_on_a_hub_project_whose_shared_layout_is_hand_edited(
        qapp, make_window, tmp_path):
    """A fresh bench (no working.json) of a hub project whose shared layout a foreign
    tool or a hand edit made "panels": 5: the window is built and opens the project,
    as 1.4.2's did (the file is kept aside and reported)."""
    from tests.test_hub_offline import _rec
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("hubX", "Shared X"))
    w._switch_project("hubX")
    p = w._project_mgr.active
    assert p.is_hub and p.layouts()
    w.close()
    if os.path.exists(p.working_path):
        os.remove(p.working_path)
    for name in p.layouts():
        _hand_edit(p.layout_path(name), lambda d: d.__setitem__("layout", {"panels": 5}))
    w2 = make_window(app_dir=app_dir)             # the constructor opens it
    assert w2._project_mgr.active.id == "hubX"


# -- the front tab follows a wheel or a key on the tab bar ---------------------------

def test_a_wheel_over_a_tab_bar_changes_the_front_tab_for_good(
        qapp, make_window, tmp_path):
    """The mouse wheel over a tab bar brings another tab to the front (Linux and
    Windows) without a press: it is this bench's front tab from then on, through a
    panel added and through a restart (1.4.2 saved the visible tab)."""
    from qtpy.QtCore import QPoint, QPointF, Qt
    from qtpy.QtGui import QWheelEvent
    from qtpy.QtWidgets import QApplication, QTabBar
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    bar = [b for b in w.workspace.findChildren(QTabBar)
           if b.isVisible() and b.count() == 3][0]
    before = bar.tabText(bar.currentIndex())
    pos = bar.tabRect(bar.currentIndex()).center()
    ev = QWheelEvent(QPointF(pos), QPointF(bar.mapToGlobal(pos)), QPoint(0, 0),
                     QPoint(0, -120), Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(bar, ev)
    _pump(qapp, 3000, lambda: not w._arranger.busy)
    _pump(qapp, 50)
    shown = bar.tabText(bar.currentIndex())
    assert shown != before
    titles = {v: k for k, v in ids.items()}
    assert titles[A.fronts(w._arranger.tree())[ids["N1"]]] == shown
    assert w._arrangement_timer.isActive()
    w.dashboard.add_panel("numeric", title="Added")
    _pump(qapp, 150)
    assert _fronts(w) == [shown]
    w.close()
    w2 = _restart(qapp, make_window, app_dir)
    assert _fronts(w2) == [shown]


# -- a drag between two dock areas sets those two only -------------------------------

def test_dragging_between_two_dock_areas_sets_only_those_two(qapp, make_window):
    """The separator between the top area and the middle row takes the measured ratio
    of those two; the left/right split of the middle row, held at a panel's minimum
    width, keeps its intended shares (a clamp is never written into the intent), and
    a drag between left and right leaves the top area's share alone."""
    three = {"areas": {
        "top": {"size": 0.4, "node": {"panel": "T"}},
        "left": {"size": 0.97, "node": {"panel": "L"}},
        "right": {"size": 0.03, "node": {"panel": "R"}}}, "groups": {}}
    panels = [("chart", t, None) for t in ("T", "L", "R")]
    w = _start(qapp, make_window, (1200, 900))
    ids, intent = _build(qapp, w, three, panels)
    ws = w.workspace
    t = ws.panel_docks()[ids["T"]].geometry()
    _drag(qapp, w, ws, t.x() + t.width() // 3, t.y() + t.height() + 2, 0, 80)
    after = w._arranger.tree()
    assert after["areas"]["top"]["size"] > intent["areas"]["top"]["size"] + 0.05
    for side in ("left", "right"):
        assert after["areas"][side]["size"] == intent["areas"][side]["size"], side
    left = ws.panel_docks()[ids["L"]].geometry()
    _drag(qapp, w, ws, left.x() + left.width() + 2, left.y() + left.height() // 2, -200)
    last = w._arranger.tree()
    assert last["areas"]["top"]["size"] == after["areas"]["top"]["size"]
    assert last["areas"]["right"]["size"] > after["areas"]["right"]["size"]


# -- the per-machine store: a moved project, a lock ----------------------------------

def test_the_store_follows_the_project_to_its_hub_copy(qapp, make_window, tmp_path):
    """Share project keeps the project's id and works on in the ☁ copy's folder: the
    store follows it, so every change after the share is still recorded."""
    from ferrodac.core.projects import Project
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    _build(qapp, w)
    mgr = w._project_mgr
    p = mgr.active
    w._do_autosave()
    store_path = app_dir / "arrangements" / f"{p.id}.json"
    hp = Project.create(str(tmp_path / "hubcopy"), "copy")
    hp.meta["id"] = p.id
    mgr._by_id[p.id] = hp                          # what share + untrack leave active
    assert mgr.active is hp
    t = w._arranger.tree()
    t["areas"]["top"]["node"]["sizes"] = [0.7, 0.3]
    w._arranger.apply(t)
    w._arranger.first_pass()
    _pump(qapp, 100)
    w._write_session(hp.working_path, working=True)     # _move_binding_to_hub_copy
    with open(hp.working_path, encoding="utf-8") as fh:
        data = json.load(fh)
    rec = json.loads(store_path.read_text(encoding="utf-8"))
    assert rec["working_sig"] == A.blob_signature(data["dock"]["workspace"])
    assert rec["unbound"]["local"]["areas"]["top"]["node"]["sizes"] == [0.7, 0.3]


def test_a_store_that_cannot_be_written_never_fails_the_layout_save(
        qapp, make_window, tmp_path):
    """The store locked (an antivirus or backup tool on Windows): working.json and the
    named layout are still saved, the status bar does not say the layout was NOT
    autosaved, and the store is written at the next save once it can be."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    _build(qapp, w)
    p = w._project_mgr.active
    w._write_session(p.layout_path("Main"))
    w._active_layout_path = p.layout_path("Main")
    w._do_autosave()
    store = w._arrangement_store()
    os.makedirs(store.path + ".tmp")                     # its next write fails
    w.dashboard.add_panel("numeric", title="Added")      # a change to record
    _pump(qapp, 100)
    w._autosave_timer.stop()
    w.statusBar().clearMessage()
    mtime = os.stat(p.working_path).st_mtime_ns
    time.sleep(0.02)
    w._do_autosave()
    assert os.stat(p.working_path).st_mtime_ns != mtime
    assert "NOT autosaved" not in w.statusBar().currentMessage()
    assert store.dirty
    os.rmdir(store.path + ".tmp")
    w._do_autosave()
    rec = json.loads(open(store.path, encoding="utf-8").read())
    # a solo project keeps its arrangement as the layout's own (Q-A6: no `local`)
    assert len(A.tree_leaves(rec["layouts"]["Main"]["shared"])) == len(w.dashboard.panels())


def test_a_store_that_could_not_be_read_is_read_again(qapp, make_window, tmp_path):
    """A store that could not be read at the open (a passing lock) is not written
    over while it cannot be read, and is read and written again once it can."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    _build(qapp, w)
    p = w._project_mgr.active
    path = A.ArrangementStore.path_for(str(app_dir), p.id)
    if os.path.exists(path):
        os.remove(path)
    os.makedirs(path)                                    # unreadable now
    w._arr_store = None
    w._do_autosave()
    assert os.path.isdir(path)                           # left alone
    os.rmdir(path)
    w._do_autosave()
    assert os.path.isfile(path), "the store was never read again"
    rec = json.loads(open(path, encoding="utf-8").read())
    assert rec["working_sig"] and rec["unbound"]["local"]


def test_a_locked_store_does_not_stop_the_hub_catch_up(qapp, make_window, tmp_path):
    """The hub's first record brings a colleague's newer layout after a restart: the
    working session written before the reopen is saved even with the store locked,
    so the catch-up still shows the colleague's version."""
    from tests.test_shared_layout_binding import (
        _closed_while_a_renames, _ProjectsHub, _shown)
    hub = _ProjectsHub()
    _a, b = _closed_while_a_renames(qapp, make_window, tmp_path, hub)
    store = b._arrangement_store()
    os.makedirs(store.path + ".tmp")
    store.dirty = True                                   # a change not saved yet
    hub.snapshot(b)
    _pump(qapp, 300)
    assert _shown(b) == ["Pressure NEW"]


# -- the open reports a group that did not restore; an import not yet arranged -------

def test_a_group_that_does_not_restore_is_reported_with_the_open(
        qapp, make_window, tmp_path, monkeypatch):
    """The decoder's fallback restores a group box's blob the 1.4.2 way; when that
    raises, the open's problems (and the status bar) name it, as in 1.4.2."""
    from ferrodac.ui.workspace import GroupPanel
    w = _start(qapp, make_window, (780, 740), side=False)
    ids, _intent = _build(qapp, w)
    path = str(tmp_path / "s.json")
    w._write_session(path)
    _hand_edit(path, lambda d: d.pop("arrangement"))   # a file 1.4.2 wrote: no key

    def refuse(data):
        raise A.BlobError("a Qt state this build does not read")

    def broken(self, state):
        raise RuntimeError("a damaged group blob")
    monkeypatch.setattr(A, "tree_from_session", refuse)
    monkeypatch.setattr(GroupPanel, "set_state", broken)
    problems = w.open_session(path)
    assert any(ids["Turbo"] in p and "not restored" in p for p in problems), problems
    assert "not restored" in w.statusBar().currentMessage()


def test_an_import_nobody_arranged_yet_is_not_recorded(qapp, make_window, tmp_path):
    """Between an import no open arranged and the next turn (which adopts what Qt
    shows) the intent is still the previous layout's: a working.json written then
    does not record it under the new layout."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    p = w._project_mgr.active
    w._do_autosave()
    w.dashboard.import_layout({"panels": [{"id": "chart-x", "kind": "chart",
                                           "title": "X", "state": {}}]})
    assert not w._arranger.ready
    w._write_session(p.working_path, working=True)
    rec = json.loads(open(A.ArrangementStore.path_for(str(app_dir), p.id),
                          encoding="utf-8").read())
    assert A.diff(intent, rec["unbound"]["local"]) == []
    _pump(qapp, 100)
    assert w._arranger.ready and A.tree_leaves(w._arranger.tree()) == ["chart-x"]


# -- File ▸ Open of a layout someone else wrote since ---------------------------------

def test_file_open_shows_a_layout_file_written_since_by_someone_else(
        qapp, make_window, tmp_path):
    """File ▸ Open of a layout shows this bench's own arrangement of it while the file
    still holds the blobs this bench last wrote or loaded there; once someone else
    wrote it (a colleague, 1.4.2, a copy from a synced folder) it shows the file's
    arrangement, as 1.4.2 did, and this bench's is kept in its record (before)."""
    app_dir = tmp_path / "app"
    w = _start(qapp, make_window, (780, 740), app_dir, side=False)
    ids, intent = _build(qapp, w)
    p = w._project_mgr.active
    path = p.layout_path("Main")
    w._write_session(path)
    w._active_layout_path = path
    w._do_autosave()
    w._autosave_timer.stop()
    w._open_layout(path)                               # unchanged: this bench's own
    _pump(qapp, 100)
    assert w._arranger.tree() == intent
    theirs = w._arranger.tree()
    theirs["areas"]["top"]["node"]["sizes"] = [0.6, 0.4]
    w._arranger.apply(theirs)
    w._arranger.first_pass()
    _pump(qapp, 100)
    blob = w._b64(w.workspace.saveState())             # their arrangement's blob
    w._arranger.apply(intent)
    w._arranger.first_pass()
    _pump(qapp, 100)
    def theirs_by_142(d):                              # 1.4.2 drops the key it does not
        d["dock"]["workspace"] = blob                  # know and writes its own blob
        d.pop("arrangement", None)
    _hand_edit(path, theirs_by_142)
    w._open_layout(path)
    _pump(qapp, 100)
    shown = w._arranger.tree()["areas"]["top"]["node"]["sizes"]
    assert abs(shown[0] - 0.6) < 0.01, shown
    store = w._arrangement_store()
    kept = store.before("Main")
    assert kept is not None and kept["why"] == "file changed"
    assert A.diff(intent, kept["tree"]) == []
    other = p.layout_path("Other")                     # another layout, then back,
    w._write_session(other)                            # before any autosave: the
    w._open_layout(other)                              # record is the file's already
    w._autosave_timer.stop()
    w._open_layout(path)
    _pump(qapp, 100)
    assert abs(w._arranger.tree()["areas"]["top"]["node"]["sizes"][0] - 0.6) < 0.01
    w._do_autosave()                                   # theirs is this bench's now
    w._open_layout(path)
    _pump(qapp, 100)
    assert abs(w._arranger.tree()["areas"]["top"]["node"]["sizes"][0] - 0.6) < 0.01
    assert store.before("Main")["why"] == "file changed"
