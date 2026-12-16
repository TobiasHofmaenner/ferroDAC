"""Layout fidelity probes (user request 2026-12-15): a layout must come back exactly
as it was left — splitter ratios, order and placement.

The guards pass: within one workspace area of a fixed size, a saveState/restoreState
round trip is pixel-exact and keeps the tab order and the current tab; a group's inner
split survives a layout round trip; a restart brings the arrangement back at the final
window size, keeps a strip the user dragged taller, and keeps the ratios a save made
while clamped; a drag is saved at once (PR 14a, DESIGN §8.5.3). Every other test is an
xfail(strict=True) probe of a measured fidelity loss, with the PR that fixes it and the
cause in its reason. When a fix lands its probe XPASSes, which strict turns into a
failure: drop the marker then and keep the test as the regression guard.

Since 1.4.3 only a user's gesture changes the arrangement a bench keeps: a
``resizeDocks``, ``splitDockWidget`` or ``tabifyDockWidget`` from code is undone by
the next size pass or open. The probes therefore arrange the panels the way a user
does: a separator dragged with the mouse (``_drag``, sent through the window like a
real click), or a dock moved while Edit layout is on (``_in_edit_layout``: leaving
Edit layout takes the new structure).
"""

import json
import os
import time

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui


def _pump(qapp, ms=60, cond=None):
    end = time.time() + ms / 1000
    while time.time() < end:
        qapp.processEvents()
        if cond is not None and cond():
            break
        time.sleep(0.002)
    qapp.processEvents()


def _area(qapp, w=1000, h=700):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    area = WorkspaceArea()
    area.resize(w, h)
    area.show()
    _pump(qapp, 30)
    return Dashboard(area, engine, DeviceManager([], engine=engine, registry=None)), area


def _dock(dash, pid):
    return dash._area_for(pid)._docks[dash.panel(pid)]


def _rects(dash):
    """Visible panel docks' rects in their own area (a tab hidden behind another is
    parked off-area by Qt and left out)."""
    out = {}
    for pid in dash._panels:
        g = _dock(dash, pid).geometry()
        if _dock(dash, pid).isVisible() and g.x() >= 0 and g.y() >= 0:
            out[pid] = g.getRect()
    return out


def _tabs(area):
    from qtpy.QtWidgets import QTabBar
    return [[bar.tabText(i) + ("*" if i == bar.currentIndex() else "")
             for i in range(bar.count())]
            for bar in area.findChildren(QTabBar) if bar.isVisible()]


def _drag(qapp, w, area, x, y, dx, dy=0, steps=6):
    """A real mouse drag from (x, y) of ``area`` by (dx, dy), sent through the window
    (QTest's QWindow overload is delivered like a real click: the press reaches the
    area under the cursor). Waits until the gesture is taken."""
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


def _gap_right_of(dock):
    """A point in the separator right of ``dock`` (its area's coordinates)."""
    g = dock.geometry()
    return g.x() + g.width() + 2, g.y() + g.height() // 2


def _gap_below(dock):
    g = dock.geometry()
    return g.x() + g.width() // 2, g.y() + g.height() + 2


def _in_edit_layout(qapp, w, change):
    """Make ``change`` (dock moves) the way a user does: in Edit layout. Leaving it
    takes the new structure into this bench's arrangement."""
    w.edit_action.setChecked(True)
    _pump(qapp, 30)
    change()
    _pump(qapp, 60)
    w.edit_action.setChecked(False)
    _pump(qapp, 60)


def _hide_side_docks(w):
    """The offscreen screen is 800x800: hide the side docks so the workspace has room
    (the window state keeps them hidden across a restart)."""
    for d in w._outer_docks():
        if d.objectName() not in ("LogDock", "PlayerDock"):
            d.hide()


def _restart(qapp, make_window, app_dir):
    """The entry point's order: construct, show(), the restore runs on the first
    event-loop turn (_init_session_persistence → _restore_and_enable_autosave)."""
    w = make_window(app_dir=app_dir)
    w.show()
    for _ in range(100):
        _pump(qapp, 20)
        if w._autosave_on:
            break
    _pump(qapp, 200)
    return w


# -- guards: what already holds ----------------------------------------------------------

def test_same_size_round_trip_is_pixel_exact_and_keeps_tabs(qapp):
    from qtpy.QtCore import Qt
    H, V = Qt.Orientation.Horizontal, Qt.Orientation.Vertical
    dash, area = _area(qapp)
    try:
        a, b, c = (dash.add_panel("numeric", title=t) for t in "abc")
        x, y = (dash.add_panel("numeric", title=t) for t in "xy")
        area.splitDockWidget(_dock(dash, a), _dock(dash, b), H)
        area.splitDockWidget(_dock(dash, a), _dock(dash, c), V)
        area.tabifyDockWidget(_dock(dash, b), _dock(dash, x))
        area.tabifyDockWidget(_dock(dash, x), _dock(dash, y))
        _pump(qapp)
        _dock(dash, x).raise_()
        area.resizeDocks([_dock(dash, a), _dock(dash, b)], [260, 734], H)
        area.resizeDocks([_dock(dash, a), _dock(dash, c)], [180, 514], V)
        _pump(qapp)
        layout, blob = dash.export_layout(), area.saveState()
        rects, tabs = _rects(dash), _tabs(area)
        assert tabs == [["b", "x*", "y"]]
        dash2, area2 = _area(qapp)
        try:
            dash2.import_layout(layout)
            assert area2.restoreState(blob)
            _pump(qapp)
            assert _rects(dash2) == rects
            assert _tabs(area2) == tabs
            assert bytes(area2.saveState()) == bytes(blob)       # stable: no drift
        finally:
            area2.close()
    finally:
        area.close()


def test_group_inner_split_survives_a_layout_round_trip(qapp):
    """Bug a (DESIGN §8.5.7): import_layout no longer applies a group box's inner
    blob while the group's area is 100x30 and hidden (Qt fitted the saved sizes into
    that, and a 25/75 split came back 50/50); by default it applies it on the next
    turn, once the caller has arranged the outer area."""
    from qtpy.QtCore import Qt
    H = Qt.Orientation.Horizontal
    dash, area = _area(qapp)
    try:
        g = dash.add_panel("group", title="G")
        other = dash.add_panel("numeric", title="X")
        a = dash.add_panel("numeric", title="a", group=g)
        b = dash.add_panel("numeric", title="b", group=g)
        area.splitDockWidget(_dock(dash, g), _dock(dash, other), H)
        group = dash.panel(g)
        assert group is not None
        inner = group.area
        inner.splitDockWidget(_dock(dash, a), _dock(dash, b), H)
        _pump(qapp)
        area.resizeDocks([_dock(dash, g), _dock(dash, other)], [700, 294], H)
        _pump(qapp)
        inner.resizeDocks([_dock(dash, a), _dock(dash, b)],
                          [inner.width() // 4, inner.width() * 3 // 4], H)
        _pump(qapp)
        layout, blob, rects = dash.export_layout(), area.saveState(), _rects(dash)
        wa, wb = rects[a][2], rects[b][2]
        assert wb > 2 * wa                                       # the split is uneven
        dash2, area2 = _area(qapp)
        try:
            dash2.import_layout(layout)                          # the app's order
            area2.restoreState(blob)
            _pump(qapp, 100)
            assert _rects(dash2) == rects
        finally:
            area2.close()
    finally:
        area.close()


def test_restart_keeps_the_bottom_strip_and_the_workspace_size(qapp, make_window, tmp_path):
    """_slim_bottom_dock runs only on a fresh start (no window state restored): a
    Player/Log strip the user dragged taller survives a restart, and the workspace
    keeps its size (PR 14a)."""
    from qtpy.QtCore import Qt
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    if getattr(w, "player_dock", None) is None:
        pytest.skip("no Player dock (durable store unavailable)")
    w.resize(780, 740)
    w.move(10, 30)
    w.show()
    _pump(qapp, 200)
    w.resizeDocks([w.log_dock], [260], Qt.Orientation.Vertical)
    _pump(qapp, 100)
    strip, ws = w.player_dock.height(), w.workspace.size().toTuple()
    assert strip > w.log_panel.sizeHint().height() + 20          # dragged taller
    w.close()                                                    # closeEvent autosaves
    w2 = _restart(qapp, make_window, app_dir)
    assert (w2.player_dock.height(), w2.workspace.size().toTuple()) == (strip, ws)


def test_restart_applies_the_workspace_arrangement_at_the_final_size(
        qapp, make_window, tmp_path):
    """1.4.2 restored the workspace blob on the first turn after show(), before the
    window's own geometry and dock state, at the constructor's 1320x840: Qt fitted the
    saved sizes into that intermediate size first (a row of readouts came back evenly
    divided). The arrangement is now a tree of fractions applied after the window, and
    the Keeper re-sizes it in every later resize: the first frame painted and the
    settled one both show the saved fractions at the final size (to the pixel)."""
    from qtpy.QtCore import QEvent, QObject
    from qtpy.QtWidgets import QWidget
    from ferrodac.core import arrangement as A
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.resize(780, 700)                               # not the constructor's 1320x840
    w.move(10, 30)
    w.show()
    _pump(qapp, 200)
    _hide_side_docks(w)
    d = w.dashboard
    d.import_layout({})
    nums = [d.add_panel("numeric", title=t) for t in ("a", "b", "c")]
    chart = d.add_panel("chart", title="chart")
    tree = {"format": 1, "areas": {"top": {"size": 1.0, "node": {
        "split": "v", "sizes": [0.3, 0.7], "items": [
            {"split": "h", "sizes": [0.2, 0.3, 0.5],
             "items": [{"panel": p} for p in nums]},
            {"panel": chart}]}}}, "groups": {}}
    w._arranger.apply(tree)                         # this bench's arrangement
    w._arranger.first_pass()
    _pump(qapp, 100)
    w.close()

    def off_by_px(win):
        """The largest difference, in pixels, between each dock and its cell."""
        ws = win.workspace
        want = A.cells(win._arranger.tree(), ws.width(), ws.height(),
                       ws.style().pixelMetric(
                           ws.style().PixelMetric.PM_DockWidgetSeparatorExtent, None, ws))
        docks = ws.panel_docks()
        return max(max(abs(docks[p].width() - cw), abs(docks[p].height() - ch))
                   for p, (cw, ch) in want.items())
    w2 = make_window(app_dir=app_dir)
    first = []

    class FirstPaint(QObject):
        def eventFilter(self, obj, ev):  # noqa: N802
            if (not first and ev.type() == QEvent.Type.Paint and isinstance(obj, QWidget)
                    and (obj is w2.workspace or w2.workspace.isAncestorOf(obj))):
                first.append((w2.workspace.size().toTuple(), off_by_px(w2)))
            return False
    spy = FirstPaint()
    qapp.installEventFilter(spy)
    try:
        w2.show()
        for _ in range(100):
            _pump(qapp, 20)
            if w2._autosave_on:
                break
        _pump(qapp, 200)
    finally:
        qapp.removeEventFilter(spy)
    assert w2.geometry().getRect() == (10, 30, 780, 700) or w2.size().toTuple() == (780, 700)
    assert A.diff(tree, w2._arranger.tree()) == []
    assert first and first[0][0] == w2.workspace.size().toTuple()   # the final size
    assert first[0][1] <= 1 and off_by_px(w2) <= 1


@pytest.mark.xfail(strict=True, reason=(
    "PR 14b (DESIGN §8.5.4 rule 3): _switch_project into a project that has named "
    "layouts but no working.json (a fresh clone, a hub project's first open, a project "
    "whose layouts arrived by git) imports only data['layout'] (_open_first_layout) "
    "and drops the file's arrangement: 14a places every panel side by side (place "
    "extras), as 1.4.2 did (measured: a 2-column/3-row arrangement became 5 panels "
    "124 px wide, full height). 14b shows the file's arrangement (its key, else its "
    "blob decoded), to within 1 px."))
def test_switching_to_a_project_with_only_named_layouts_keeps_the_arrangement(
        qapp, make_window, tmp_path):
    from qtpy.QtCore import Qt
    w = make_window(app_dir=tmp_path / "app")
    w.resize(780, 740)
    w.show()
    _pump(qapp, 200)
    _hide_side_docks(w)
    d = w.dashboard
    d.import_layout({})
    top = d.add_panel("numeric", title="top")
    bottom = d.add_panel("numeric", title="bottom")
    _pump(qapp, 100)
    _in_edit_layout(qapp, w, lambda: w.workspace.splitDockWidget(
        _dock(d, top), _dock(d, bottom), Qt.Orientation.Vertical))
    h = w.workspace.height()
    x, y = _gap_below(_dock(d, top))
    _drag(qapp, w, w.workspace, x, y, 0, h * 3 // 10 - y)
    rects = _rects(d)
    other = w._project_mgr.track(str(tmp_path / "Other"), "Other")
    w._write_session(other.layout_path("Bench"))     # the named layout, as saved
    w._switch_project(other.id)
    _pump(qapp, 200)
    got = _rects(w.dashboard)
    assert got.keys() == rects.keys()
    assert all(abs(u - v) <= 1 for k in rects for u, v in zip(got[k], rects[k], strict=True))


@pytest.mark.xfail(strict=True, reason=(
    "PR 14b (Q-A3; moved to a hub project then, with a solo counterpart): "
    "_open_layout calls open_session(path) with geometry=True (app.py:4548-4552 → "
    "4482-4485): a named layout carries the saving machine's window geometry and "
    "outer dock state, so opening a colleague's layout moves and resizes this window "
    "and resets its side docks (measured 1400x900 at 42,32 → 917x640 at 502,302; "
    "navigator 373 → 240 px). Window chrome is per-machine state."))
def test_opening_a_named_layout_keeps_this_machines_window(qapp, make_window, tmp_path):
    w = make_window(app_dir=tmp_path / "app")
    w.resize(600, 500)
    w.move(150, 120)
    w.show()
    _pump(qapp, 200)
    path = w._project_mgr.active.layout_path("Theirs")
    w._write_session(path)                           # "their" window: 600x500 at 150,120
    w.resize(740, 680)
    w.move(10, 30)
    _pump(qapp, 200)
    mine = w.geometry().getRect()
    w._open_layout(path)
    _pump(qapp, 200)
    assert w.geometry().getRect() == mine


def test_dragging_a_splitter_schedules_an_autosave(qapp, make_window, tmp_path):
    """A separator dragged with the mouse is saved at once (with the usual 1.5 s
    debounce): this bench's arrangement record and its working.json are written, the
    open named layout's file is not (a gesture never writes a shared file). 1.4.2
    scheduled nothing, so a crash lost the drag (PR 14a, DESIGN §8.5.3)."""
    w = make_window(app_dir=tmp_path / "app")
    w.resize(780, 700)
    w.show()
    _pump(qapp, 200)
    _hide_side_docks(w)
    d = w.dashboard
    d.import_layout({})
    a = d.add_panel("numeric", title="a")
    d.add_panel("numeric", title="b")
    _pump(qapp, 100)
    p = w._project_mgr.active
    path = p.layout_path("Bench")
    w._write_session(path)
    w._active_layout_path = path
    assert w._autosave_on
    w._do_autosave()
    w._autosave_timer.stop()
    named = open(path, "rb").read()
    working = open(p.working_path, "rb").read()
    store = w._arrangement_store()
    before = store.local("Bench")
    x, y = _gap_right_of(_dock(d, a))
    _drag(qapp, w, w.workspace, x, y, -120)
    assert w._arrangement_timer.isActive()           # the save is scheduled
    w._arrangement_timer.stop()
    w._save_arrangement()                            # what the debounce runs
    from ferrodac.core import arrangement as A
    from ferrodac.core.arrangement import ArrangementStore
    on_disk = ArrangementStore.load(store.path).local("Bench")
    assert before is not None and on_disk is not None
    assert A.diff(before, on_disk)                   # the drag is in the record
    assert A.diff(on_disk, w._arranger.tree()) == []
    assert open(p.working_path, "rb").read() != working
    assert open(path, "rb").read() == named          # the layout file is untouched
    assert not w._autosave_timer.isActive()


@pytest.mark.xfail(strict=True, reason=(
    "Stays xfail by decision 5 (DESIGN §8.5.1): content that arrives while a layout is "
    "open is shown at the next reopen, never re-applied to the dashboard on screen. A "
    "newer version of the OPEN named layout arriving by git (_on_project_synced) or as "
    "a hub record (Project.apply_record) is written to layouts/ but not loaded, and the "
    "next autosave rewrites that file from the dashboard (1.4.2's reopen_choice keeps "
    "a copy aside where it must)."))
def test_an_arriving_version_of_the_open_layout_is_not_overwritten(
        qapp, make_window, tmp_path):
    w = make_window(app_dir=tmp_path / "app")
    w.show()
    _pump(qapp, 200)
    w.dashboard.import_layout({})
    w.dashboard.add_panel("numeric", title="mine")
    p = w._project_mgr.active
    path = p.layout_path("Bench")
    w._write_session(path)
    w._active_layout_path = path
    theirs = json.load(open(path, encoding="utf-8"))
    theirs["layout"]["panels"][0]["title"] = "THEIRS"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(theirs, fh)
    w._on_project_synced(p.id, ["layouts/Bench.json"])  # what a git arrival does
    _pump(qapp, 100)
    w._do_autosave()                                     # the next edit's autosave
    with open(path, encoding="utf-8") as fh:
        on_disk = json.load(fh)["layout"]["panels"][0]["title"]
    shown = [pp.title for pp in w.dashboard.panels()]
    assert on_disk == "THEIRS" or "THEIRS" in shown


@pytest.mark.xfail(strict=True, reason=(
    "PR 14d: "
    "TimelineWindow is WA_DeleteOnClose and rebuilt on every open with resize(1100, 720) "
    "(timeline.py:602-603) and fixed splitter sizes (vsplit.setSizes, timeline.py:951-952); "
    "_save_state (timeline.py:1312-1321) keeps only the checked sources and the speed, "
    "so its size, position and the chart/video/ribbon split are lost on every reopen."))
def test_timeline_reopens_with_its_size_and_split(qapp, make_window, tmp_path):
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QSplitter
    w = make_window(app_dir=tmp_path / "app")
    w._open_timeline()
    tl = w._timeline_win
    if tl is None:
        pytest.skip("timeline unavailable (no durable store)")
    _pump(qapp, 100)
    tl.resize(760, 560)
    vsplit = [s for s in tl.findChildren(QSplitter) if s.orientation() == Qt.Orientation.Vertical][0]
    total = sum(vsplit.sizes())
    want = [total - total // 3] + [0] * (vsplit.count() - 2) + [total // 3]
    vsplit.setSizes(want)
    _pump(qapp, 50)
    saved = (tl.size().toTuple(), vsplit.sizes())
    tl.close()
    _pump(qapp, 100)
    w._open_timeline()
    tl2 = w._timeline_win
    _pump(qapp, 100)
    vsplit2 = [s for s in tl2.findChildren(QSplitter)
               if s.orientation() == Qt.Orientation.Vertical][0]
    assert (tl2.size().toTuple(), vsplit2.sizes()) == saved
    tl2.close()


# -- probes: shared-layout rewrite, order, view state, clamped saves ------------------

def _shares(dash, pids, axis):
    """Each dock's share of the summed width (axis 2) or height (axis 3), in %."""
    sizes = [_dock(dash, p).geometry().getRect()[axis] for p in pids]
    return [round(100.0 * s / sum(sizes), 1) for s in sizes]


@pytest.mark.xfail(strict=True, reason=(
    "PR 14b (bug b; plus hub and git-remote variants): "
    "The first switch into a project whose named layout arrived by git or the hub (no "
    "per-machine working.json) imports only data['layout'] (app.py:2801-2811) yet binds "
    "that file as the live autosave target (_active_layout_path = path, app.py:2812); "
    "the next autosave (_do_autosave → _write_session(self._active_layout_path), "
    "app.py:4394-4396) then rewrites the SHARED file's dock['workspace'] and "
    "dock['window'] with the default arrangement, and a hub project republishes it "
    "(_republish_active_if_hub, app.py:4400). Measured: a saved Readout|Gauge|Bars tab "
    "stack came back as three side-by-side docks, and re-opening the rewritten file "
    "gave the same."))
def test_first_open_of_a_shared_layout_does_not_rewrite_its_arrangement(
        qapp, make_window, tmp_path):
    w = make_window(app_dir=tmp_path / "app")
    w.resize(780, 700)
    w.show()
    _pump(qapp, 200)
    d = w.dashboard
    d.import_layout({})
    a, b, c = (d.add_panel("numeric", title=t) for t in ("Readout", "Gauge", "Bars"))
    _pump(qapp, 100)

    def tab_them():
        w.workspace.tabifyDockWidget(_dock(d, a), _dock(d, b))
        w.workspace.tabifyDockWidget(_dock(d, b), _dock(d, c))
        _pump(qapp, 100)
        _dock(d, b).raise_()
    _in_edit_layout(qapp, w, tab_them)
    _pump(qapp, 100)
    saved_tabs = _tabs(w.workspace)
    assert saved_tabs == [["Readout", "Gauge*", "Bars"]]
    shared = w._project_mgr.track(str(tmp_path / "Shared"), "Shared")
    path = shared.layout_path("Bench")
    w._write_session(path)              # the colleague's layout, as it arrives by git/hub
    w._autosave_on = True
    w._switch_project(shared.id)        # first open on this machine: no working.json
    _pump(qapp, 100)
    assert w._active_layout_path == path
    w._do_autosave()                    # what the 1.5 s debounce runs
    w.open_session(path)                # read back what is now in the shared file
    _pump(qapp, 200)
    assert _tabs(w.workspace) == saved_tabs


@pytest.mark.xfail(strict=True, reason=(
    "PR 15 (the panel_order rider, round-tripped through the file): "
    "A Bars panel draws its bars and a 7-seg display stacks its readouts in ROUTING "
    "order (BarsPanel._order panels.py:3493-3497, NumericPanel._readouts panels.py:1871), "
    "but export_layout saves routes as {source: sorted(sinks)} keyed by the source's "
    "first-ever route (workspace.py:1038-1040) and _import_layout_inner replays them in "
    "that key order (workspace.py:1199-1204): routing S2 then S1 into a Bars panel (S1 "
    "already feeding a chart) comes back S1, S2. Neither panel's state() records an "
    "order."))
def test_bar_and_readout_order_survive_a_layout_round_trip(qapp):
    dash, area = _area(qapp)
    try:
        chart, bars, num = (dash.add_panel(k) for k in ("chart", "bars", "numeric"))
        s1, s2 = dash.add_panel("slider", title="S1"), dash.add_panel("slider", title="S2")
        k1, k2 = f"ui/{s1}", f"ui/{s2}"
        dash.set_route(k1, chart, True, push=False)      # S1 is routed somewhere first
        for sink in (bars, num):
            dash.set_route(k2, sink, True, push=False)   # then S2 → bars/readouts
            dash.set_route(k1, sink, True, push=False)   # then S1
        order = (list(dash.panel(bars)._order), list(dash.panel(num)._readouts))
        assert order == ([k2, k1], [k2, k1])
        layout = json.loads(json.dumps(dash.export_layout()))   # through the file format
        dash2, area2 = _area(qapp)
        try:
            dash2.import_layout(layout)
            assert (list(dash2.panel(bars)._order),
                    list(dash2.panel(num)._readouts)) == order
        finally:
            area2.close()
    finally:
        area.close()


@pytest.mark.xfail(strict=True, reason=(
    "PR 15 (split by Q-A4: the Y range per machine, the legend in the arrangement): "
    "ChartPanel.state() (panels.py:1063-1068) saves only ylabel, the σ band and an "
    "explicit log choice: a Y range the user zoomed to, the Y autorange-off that goes "
    "with it, and a legend the user dragged aside are not in the layout, so a reopened "
    "chart autoranges Y and puts the legend back at its default offset (measured: Y "
    "10..20 manual → autorange on; legend (40, 60) → (-10, 10))."))
def test_chart_view_state_survives_a_layout_round_trip(qapp):
    dash, area = _area(qapp)
    try:
        pid = dash.add_panel("chart", title="P")
        ch = dash.panel(pid)
        ch.apply_config({"logy": False})
        ch.plot.setYRange(10, 20, padding=0)             # the user's Y zoom
        ch._legend.setOffset((40, 60))                   # legend dragged aside
        _pump(qapp)
        vb = ch.plot.getViewBox()
        want = ([round(v, 3) for v in vb.viewRange()[1]], vb.autoRangeEnabled()[1],
                tuple(ch._legend.opts["offset"]))
        assert want == ([10.0, 20.0], False, (40, 60))
        dash2, area2 = _area(qapp)
        try:
            dash2.import_layout(json.loads(json.dumps(dash.export_layout())))
            _pump(qapp)
            ch2 = dash2.panel(pid)
            vb2 = ch2.plot.getViewBox()
            assert ([round(v, 3) for v in vb2.viewRange()[1]], vb2.autoRangeEnabled()[1],
                    tuple(ch2._legend.opts["offset"])) == want
        finally:
            area2.close()
    finally:
        area.close()


def test_a_save_while_clamped_does_not_lose_the_ratios(qapp, make_window, tmp_path):
    """The INTENDED split is kept as fractions, not as the pixels the docks measure
    when it is saved. 1.4.2 saved Qt's blob: once a window was too small the minimum
    sizes clamped, and an autosave then replaced the ratios for good (a 50/25/25
    chart|readout|readout row came back 39.2/30.5/30.4). Now a drag sets the ratios,
    a shrink clamps them on screen, an autosave and a restart follow, and growing the
    window brings the dragged ratios back (PR 14a)."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.resize(780, 700)
    w.move(10, 30)
    w.show()
    _pump(qapp, 200)
    _hide_side_docks(w)
    d = w.dashboard
    d.import_layout({})
    c = d.add_panel("chart", title="C")
    n1, n2 = d.add_panel("numeric", title="N1"), d.add_panel("numeric", title="N2")
    _pump(qapp, 100)
    full = w.workspace.width()
    x, y = _gap_right_of(_dock(d, n1))               # N1|N2 to 3/4 of the row
    _drag(qapp, w, w.workspace, x, y, full * 3 // 4 - x)
    x, y = _gap_right_of(_dock(d, c))                # C|N1 to the middle
    _drag(qapp, w, w.workspace, x, y, full // 2 - x)
    want = _shares(d, (c, n1, n2), 2)
    assert abs(want[0] - 50) < 2 and abs(want[1] - 25) < 2
    w.resize(450, 700)                               # a small window: N1/N2 clamp
    _pump(qapp, 200)
    small = _shares(d, (c, n1, n2), 2)
    assert max(abs(x - y) for x, y in zip(small, want, strict=True)) > 1.0
    w._do_autosave()                                 # …and an autosave happens
    w.close()
    w2 = _restart(qapp, make_window, app_dir)        # next day
    w2.resize(780, 700)                              # full size again
    _pump(qapp, 200)
    got = _shares(w2.dashboard, (c, n1, n2), 2)
    assert max(abs(x - y) for x, y in zip(got, want, strict=True)) <= 1.0, (got, want)


@pytest.mark.xfail(strict=True, reason=(
    "Stays xfail by decision 5 and §8.2: in a LOCAL project this bench's session wins "
    "at a restart. It restores working.json and re-binds the named layout that was "
    "open at quit (_relink_active_layout) without reading that file, so a newer "
    "version of it that arrived by git while the app was closed is not shown, and the "
    "next autosave rewrites it from the working copy (hub projects compare with "
    "core.layoutbase.reopen_choice instead)."))
def test_a_layout_that_arrived_while_closed_is_not_overwritten_at_restart(
        qapp, make_window, tmp_path):
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.show()
    _pump(qapp, 200)
    w.dashboard.import_layout({})
    w.dashboard.add_panel("numeric", title="mine")
    p = w._project_mgr.active
    path = p.layout_path("Bench")
    w._write_session(path)
    w._active_layout_path = path
    w._autosave_on = True
    w.close()                                    # working.json: active_layout = Bench
    theirs = json.load(open(path, encoding="utf-8"))
    theirs["layout"]["panels"][0]["title"] = "THEIRS"    # a git pull while closed
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(theirs, fh)
    w2 = _restart(qapp, make_window, app_dir)
    assert w2._active_layout_path == path        # the named layout is live again
    shown = [pp.title for pp in w2.dashboard.panels()]
    w2._do_autosave()
    with open(path, encoding="utf-8") as fh:
        on_disk = json.load(fh)["layout"]["panels"][0]["title"]
    assert on_disk == "THEIRS" or "THEIRS" in shown


# -- probes added by the skeptic pass: chart order, unedited rewrites, switch guard ----

@pytest.mark.xfail(strict=True, reason=(
    "PR 15 (the panel_order rider, round-tripped through the file): "
    "A chart's curves and legend are built in ROUTING order (ChartPanel adds a curve per "
    "route), but export_layout saves routes as {source: sorted(sinks)} keyed by the "
    "source's first-ever route (workspace.py:1038-1040) and _import_layout_inner replays "
    "them in that key order (workspace.py:1199-1204); ChartPanel.state() "
    "(panels.py:1063-1068) records no order. Routing S2 then S1 into a chart (S1 already "
    "feeding another chart) comes back with the legend S1, S2 (measured ['S2', 'S1'] → "
    "['S1', 'S2']); colours are per key (color_for), so only the legend and draw order "
    "change."))
def test_chart_legend_order_survives_a_layout_round_trip(qapp):
    dash, area = _area(qapp)
    try:
        first, chart = dash.add_panel("chart"), dash.add_panel("chart")
        s1, s2 = dash.add_panel("slider", title="S1"), dash.add_panel("slider", title="S2")
        k1, k2 = f"ui/{s1}", f"ui/{s2}"
        dash.set_route(k1, first, True, push=False)      # S1 is routed somewhere first
        dash.set_route(k2, chart, True, push=False)      # then S2 → the chart
        dash.set_route(k1, chart, True, push=False)      # then S1

        def legend(d):
            return [label.text for _, label in d.panel(chart)._legend.items]
        want = legend(dash)
        assert want == ["S2", "S1"]
        dash2, area2 = _area(qapp)
        try:
            dash2.import_layout(json.loads(json.dumps(dash.export_layout())))
            _pump(qapp)
            assert legend(dash2) == want
        finally:
            area2.close()
    finally:
        area.close()


@pytest.mark.xfail(strict=True, reason=(
    "PR 14b (bug b; plus hub and git-remote variants): "
    "Every manager.active_changed (each non-silent device write, a connect, an option "
    "change: manager.py:1317-1328) runs Dashboard._rebuild_device_ports, which always "
    "ends in _emit_ports (workspace.py:1342) → ports_changed → _schedule_autosave "
    "(app.py:388) → _do_autosave, which rewrites the OPEN named layout and, for a hub "
    "project, bumps and republishes the whole record (app.py:4394-4400, 2438-2442) — "
    "with no layout edit at all. On a bench with live devices the shared file is "
    "rewritten (with this machine's pixels) every few seconds; the write guard of the "
    "layout-fidelity plan (step 6) must hold against this path, not only against the "
    "first open."))
def test_device_activity_does_not_rewrite_an_unedited_named_layout(
        qapp, make_window, tmp_path):
    w = make_window(app_dir=tmp_path / "app")
    w.show()
    _pump(qapp, 200)
    w.dashboard.import_layout({})
    w.dashboard.add_panel("numeric", title="n")
    path = w._project_mgr.active.layout_path("Bench")
    w._write_session(path)
    w._active_layout_path = path
    w._autosave_on = True
    w._do_autosave()                                 # saved: nothing is edited after this
    _pump(qapp, 100)
    w._autosave_timer.stop()
    published = []
    w._republish_active_if_hub = lambda: published.append(1)
    before = os.stat(path).st_mtime_ns
    time.sleep(0.02)
    w.manager.active_changed.emit()                  # what one device write emits
    _pump(qapp, 50)
    if w._autosave_timer.isActive():
        w._autosave_timer.stop()
        w._do_autosave()                             # what the 1.5 s debounce runs
    assert (os.stat(path).st_mtime_ns, published) == (before, [])


def test_returning_to_a_project_keeps_an_unsaved_splitter_drag(qapp, make_window, tmp_path):
    """Guard: a drag that no autosave followed yet is carried by the working.json and
    the arrangement record that _switch_project writes; the named file is NOT written
    then, so the two differ with no outside change. A fix that detects 'the named
    layout changed outside the app' by comparing the two files would open the stale
    named file here and lose the drag; compare against a stored hash of the named
    file instead. (Since 1.4.3 the drag is a real one: a resizeDocks from code is not
    a gesture, and switching back re-applies this bench's arrangement.)"""
    from qtpy.QtCore import Qt
    H = Qt.Orientation.Horizontal
    w = make_window(app_dir=tmp_path / "app")
    w.resize(780, 700)
    w.show()
    _pump(qapp, 200)
    _hide_side_docks(w)
    d = w.dashboard
    d.import_layout({})
    a, b = d.add_panel("numeric", title="a"), d.add_panel("numeric", title="b")
    _pump(qapp, 100)
    _in_edit_layout(qapp, w, lambda: w.workspace.splitDockWidget(_dock(d, a), _dock(d, b), H))
    home = w._project_mgr.active
    path = home.layout_path("Bench")
    w._write_session(path)
    w._active_layout_path = path
    w._autosave_on = True
    w._do_autosave()
    x, y = _gap_right_of(_dock(d, a))
    _drag(qapp, w, w.workspace, x, y, -120)
    dragged = _rects(d)
    other = w._project_mgr.track(str(tmp_path / "Other"), "Other")
    w._switch_project(other.id)
    _pump(qapp, 100)
    w._switch_project(home.id)
    _pump(qapp, 200)
    assert w._active_layout_path == path
    assert _rects(w.dashboard) == dragged