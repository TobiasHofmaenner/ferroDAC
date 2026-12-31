"""Docks never float (user request 2026-12-15).

Users dragged panels out of the window in Edit layout and left them there as
separate floating windows; a saved layout could not bring those back reliably and
they fought full screen. Now no dock may float: in Edit layout a panel dock (also
one inside a group box) and every dock of the main window can move, tab and close
inside its own window only, so a title-bar double-click does nothing and a dock
dropped outside the window goes back where it came from. A state saved before
this (a working session, a named layout, one from a colleague) that still has a
floating dock is repaired on restore: the dock is docked again, its panel intact,
and the load logs one line for all of them. A drag that loses its mouse grab can
still strand a dock floating; toggling Edit layout or entering/leaving full screen
docks it again. Full screen keeps its exact round trip.

Offscreen Qt, a real MainWindow from the root conftest's make_window factory.
"""

import json
import logging
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    return cond()


def _dash():
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    manager = DeviceManager([], engine=engine, registry=None)
    area = WorkspaceArea()
    area.resize(900, 600)
    area.show()
    return Dashboard(area, engine, manager), area


def _panel_docks(w):
    """Every panel dock of the window: the workspace's and each group box's."""
    from ferrodac.ui.workspace import GroupPanel
    docks = list(w.workspace._docks.values())
    for panel in w.dashboard._panels.values():
        if isinstance(panel, GroupPanel):
            docks += list(panel.area._docks.values())
    return docks


def test_edit_mode_gives_no_dock_the_floatable_feature(qapp, make_window):
    from qtpy.QtWidgets import QDockWidget
    feat = QDockWidget.DockWidgetFeature
    editable = feat.DockWidgetMovable | feat.DockWidgetClosable      # never Floatable
    w = make_window()
    try:
        dash = w.dashboard
        gid = dash.add_panel("group", title="Turbo")
        inner = dash.add_panel("gauge", group=gid)
        dash.add_panel("numeric")
        assert dash.panel(inner) in dash.panel(gid).area._docks
        panels = _panel_docks(w)
        outer = w._outer_docks()
        names = {d.objectName() for d in outer}
        assert {"NavigatorDock", "SourcesDock", "SinksDock", "EventsDock", "RequestsDock",
                "DocsDock", "ProceduresDock", "LogDock"} <= names
        chrome = {"PlayerDock", "LogDock"}                 # these follow Edit layout
        for on in (True, False, True):
            w.edit_action.setChecked(on)
            for dock in panels + outer:
                assert feat.DockWidgetFloatable not in dock.features(), dock.objectName()
            for dock in panels:
                assert dock.features() == (
                    editable if on else feat.NoDockWidgetFeatures), dock.objectName()
            for dock in outer:
                if dock.objectName() in chrome:
                    assert dock.features() == (
                        editable if on else feat.NoDockWidgetFeatures)
                else:                                      # always movable + closable
                    assert dock.features() == editable, dock.objectName()
    finally:
        w.close()


def test_double_click_and_drag_out_do_not_float_a_panel(qapp):
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QApplication
    dash, area = _dash()
    try:
        a = dash.add_panel("numeric", title="A")
        b = dash.add_panel("numeric", title="B")
        gid = dash.add_panel("group", title="Turbo")
        c = dash.add_panel("numeric", group=gid, title="C")
        dash.set_edit_mode(True)
        QTest.qWaitForWindowExposed(area)
        qapp.processEvents()
        left = Qt.MouseButton.LeftButton
        none = Qt.KeyboardModifier.NoModifier
        title = QPoint(20, 6)                              # in the native title bar
        grp_area = dash.panel(gid).area
        for host, pid in ((area, a), (grp_area, c)):
            dock = host._docks[dash.panel(pid)]
            QTest.mouseDClick(dock, left, none, title)     # used to float the dock
            qapp.processEvents()
            assert not dock.isFloating() and dock.widget() is dash.panel(pid)
        dock = area._docks[dash.panel(b)]
        before = area.dockWidgetArea(dock)
        step = QApplication.startDragDistance() + 40
        QTest.mousePress(dock, left, none, title)          # grab the title bar and drop
        for k in range(1, 30):                             # the dock far outside the window
            QTest.mouseMove(dock, QPoint(20 + k * step, 6 + k * step))
            qapp.processEvents()
        QTest.mouseRelease(dock, left, none, QPoint(20 + 29 * step, 6 + 29 * step))
        assert _process_until(qapp, lambda: not dock.isFloating())   # it snaps back
        assert area.dockWidgetArea(dock) == before and dock.widget() is dash.panel(b)
        assert dock.isVisible()
    finally:
        area.close()


def test_a_saved_floating_dock_is_docked_again_on_load(qapp, make_window, tmp_path, caplog):
    from qtpy.QtCore import Qt
    w1 = make_window()
    w1.resize(1000, 700)
    w1.show()
    qapp.processEvents()
    dash = w1.dashboard
    gid = dash.add_panel("group", title="Turbo")
    inner = dash.add_panel("gauge", group=gid, title="Speed")
    top = dash.add_panel("numeric", title="Pressure")
    dash.panel(inner).apply_config({"min": 0, "max": 1500})
    # what an older build allowed: a panel, a group box's panel and a main-window dock
    # torn out as floating windows, then the session saved
    w1.workspace._docks[dash.panel(top)].setFloating(True)
    dash.panel(gid).area._docks[dash.panel(inner)].setFloating(True)
    w1.navigator_dock.setFloating(True)
    qapp.processEvents()
    path = str(tmp_path / "legacy.json")
    w1._write_session(path)
    with open(path, encoding="utf-8") as fh:         # an older build wrote no
        legacy = json.load(fh)                       # arrangement key (1.4.3)
    legacy.pop("arrangement", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(legacy, fh)
    saved = {(p["id"], p["kind"], p["title"], p.get("group"))
             for p in dash.export_layout()["panels"]}

    w2 = make_window()
    w2.resize(1000, 700)
    w2.show()
    qapp.processEvents()
    caplog.set_level(logging.INFO, logger="ferrodac")
    caplog.clear()
    assert w2.open_session(path) == []
    qapp.processEvents()
    d2 = w2.dashboard
    assert {(p["id"], p["kind"], p["title"], p.get("group"))
            for p in d2.export_layout()["panels"]} == saved          # nothing lost
    grp = d2.panel(gid)
    for host, pid in ((w2.workspace, top), (w2.workspace, gid), (grp.area, inner)):
        dock = host._docks[d2.panel(pid)]
        assert not dock.isFloating(), pid
        assert host.dockWidgetArea(dock) != Qt.DockWidgetArea.NoDockWidgetArea
        assert dock.widget() is d2.panel(pid) and dock.isVisible()
    assert d2.panel(inner).face.vmax == 1500.0                       # content intact
    assert not w2.navigator_dock.isFloating() and w2.navigator_dock.isVisible()
    assert w2.dockWidgetArea(w2.navigator_dock) == Qt.DockWidgetArea.LeftDockWidgetArea
    assert not any(d.isFloating() for d in w2._outer_docks() + _panel_docks(w2))
    redocked = [r.getMessage() for r in caplog.records if "re-docked" in r.getMessage()]
    assert len(redocked) == 1, redocked                              # one line per load
    assert "3 floating dock(s) loading legacy.json" in redocked[0]
    assert all(t in redocked[0] for t in ("Pressure", "Speed", "Workspace")), redocked


def test_a_floating_dock_with_no_area_goes_home_on_restore(qapp, make_window):
    """A floating dock the restored state does not place (no dock area at all) is
    docked in its home area: where the window built it, the top for a panel."""
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QDockWidget, QLabel
    w = make_window()
    try:
        w.removeDockWidget(w.log_dock)                 # out of every area …
        state = w.saveState()                          # … and out of this state
        w.log_dock.setFloating(True)
        assert w.dockWidgetArea(w.log_dock) == Qt.DockWidgetArea.NoDockWidgetArea
        w.restoreState(state)
        assert not w.log_dock.isFloating()
        assert w.dockWidgetArea(w.log_dock) == Qt.DockWidgetArea.BottomDockWidgetArea
        stray = QDockWidget("Stray", w.workspace)       # never added anywhere
        stray.setObjectName("panel::stray")
        stray.setWidget(QLabel("kept"))
        stray.setFloating(True)
        w.workspace.restoreState(w.workspace.saveState())
        assert not stray.isFloating() and stray.widget().text() == "kept"
        assert w.workspace.dockWidgetArea(stray) == Qt.DockWidgetArea.TopDockWidgetArea
    finally:
        w.close()


def test_full_screen_round_trip_keeps_every_dock_docked(qapp, make_window):
    from qtpy.QtWidgets import QDockWidget
    w = make_window()
    try:
        w.resize(1000, 700)
        w.show()
        qapp.processEvents()
        w.dashboard.add_panel("numeric", title="Pressure")
        # a floating dock an older build's session could still hold when full screen
        # is entered: it is docked again before the stash is taken
        w.navigator_dock.setFloating(True)
        qapp.processEvents()
        before = {d.objectName(): d.isVisible() for d in w._outer_docks()}
        layout_before = json.dumps(w.dashboard.export_layout(), sort_keys=True, default=str)

        w.fullscreen_action.trigger()                               # F11
        assert w.isFullScreen() and not w.navigator_dock.isFloating()
        assert not any(d.isVisible() for d in w._outer_docks())
        w.edit_action.setChecked(True)                              # Ctrl+E in there
        for dock in _panel_docks(w) + w._outer_docks():
            assert QDockWidget.DockWidgetFeature.DockWidgetFloatable not in dock.features()
        w.edit_action.setChecked(False)
        w._fs_escape.trigger()                                      # Esc
        qapp.processEvents()

        assert not w.isFullScreen() and w._fullscreen is None
        assert {d.objectName(): d.isVisible() for d in w._outer_docks()} == before
        assert not any(d.isFloating() for d in w._outer_docks() + _panel_docks(w))
        assert json.dumps(w.dashboard.export_layout(), sort_keys=True,
                          default=str) == layout_before              # the panels never moved
        state = bytes(w.saveState())                                 # and a second round
        w._set_fullscreen(True)                                      # trip is exact
        w._set_fullscreen(False)
        qapp.processEvents()
        assert bytes(w.saveState()) == state
        assert {d.objectName(): d.isVisible() for d in w._outer_docks()} == before
    finally:
        w.close()


def _settle(qapp):
    """Let Qt's dock animation finish: a dock docked again slides home for ~200 ms,
    and Qt starts no new drag in that window until it has."""
    _process_until(qapp, lambda: False, 0.6)


def _strand(qapp, dock, elsewhere):
    """Start dragging ``dock`` by its title bar, then lose the mouse grab (Alt+Tab
    mid-drag, another window taking the grab) so the release lands on ``elsewhere``:
    Qt never ends that drag and the dock stays a floating window."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QApplication
    left = Qt.MouseButton.LeftButton
    none = Qt.KeyboardModifier.NoModifier
    step = QApplication.startDragDistance() + 40
    QTest.mousePress(dock, left, none, QPoint(20, 6))
    for k in range(1, 6):
        QTest.mouseMove(dock, QPoint(20 + k * step, 6 + k * step))
        qapp.processEvents()
    assert dock.isFloating(), dock.objectName()                     # mid-drag
    return lambda: (dock.releaseMouse(),
                    QTest.mouseRelease(elsewhere, left, none, QPoint(5, 5)),
                    qapp.processEvents())


@pytest.fixture
def stranding(qapp, make_window):
    """A window in Edit layout with a dock in the workspace (B), one in a group box (C)
    and one of its own (Log); ``strand()`` loses the drag of each. Every test has a window
    of its own: Qt (6.9.3) itself crashes now and then when the drags of one window are
    lost over and over, which no user does (2026-12-31: 2 of 160 runs; no use of freed
    memory, no crash with one round per window, nor in plain Qt)."""
    from types import SimpleNamespace

    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QApplication
    w = make_window()
    w.resize(1000, 700)
    w.show()
    QTest.qWaitForWindowExposed(w)
    dash = w.dashboard
    dash.add_panel("numeric", title="A")
    b = dash.add_panel("numeric", title="B")
    gid = dash.add_panel("group", title="Turbo")
    c = dash.add_panel("numeric", group=gid, title="C")
    grp = dash.panel(gid).area
    docks = {"B": (w.workspace, w.workspace._docks[dash.panel(b)], dash.panel(b)),
             "C": (grp, grp._docks[dash.panel(c)], dash.panel(c)),
             "Log": (w, w.log_dock, w.log_dock.widget())}
    w.log_dock.setVisible(True)
    w.edit_action.setChecked(True)
    _settle(qapp)
    homes = {n: host.dockWidgetArea(d) for n, (host, d, _) in docks.items()}

    def strand(names=("B", "C", "Log"), elsewhere=None):
        for name in names:
            dock = docks[name][1]
            finish = _strand(qapp, dock, elsewhere or w.menuBar())
            if dock is w.log_dock:                   # a drag in progress is never cut
                w._redock_strays()                   # short, by any of the triggers
                assert dock.isFloating()
                assert QApplication.mouseButtons() != Qt.MouseButton.NoButton
            finish()
            assert dock.isFloating()                 # stranded
        assert QApplication.mouseButtons() == Qt.MouseButton.NoButton

    def all_docked():
        return all(not d.isFloating() and host.dockWidgetArea(d) == homes[n]
                   and d.widget() is content and d.isVisible()
                   for n, (host, d, content) in docks.items())
    yield SimpleNamespace(w=w, docks=docks, strand=strand, all_docked=all_docked)
    w.close()


def test_a_dock_stranded_by_a_lost_drag_is_docked_again(qapp, stranding, caplog):
    """A drag whose mouse grab is lost leaves its dock floating (the one way left to
    get a floating dock). Toggling Edit layout docks it again a turn later, as do
    entering full screen (before the stash) and leaving it; never mid-drag."""
    caplog.set_level(logging.INFO, logger="ferrodac")
    stranding.strand()
    stranding.w.edit_action.setChecked(False)            # locking (Ctrl+E) docks them
    assert _process_until(qapp, stranding.all_docked)
    msgs = [r.getMessage() for r in caplog.records if "re-docked" in r.getMessage()]
    assert len(msgs) == 1 and "3 floating dock(s) after Edit layout" in msgs[0], msgs


def test_a_stranded_dock_is_docked_before_full_screen(stranding):
    stranding.strand()
    stranding.w.fullscreen_action.trigger()              # F11 docks them before the stash
    assert stranding.w.isFullScreen()
    assert all(not d.isFloating() for _, d, _ in stranding.docks.values())


def test_a_dock_stranded_in_full_screen_is_docked_by_leaving_it(qapp, stranding):
    w = stranding.w
    w.fullscreen_action.trigger()
    _settle(qapp)
    stranding.strand(("B", "C"), w.workspace)            # (the Log dock is hidden there)
    w._fs_escape.trigger()                               # Esc docks them again too
    assert not w.isFullScreen() and stranding.all_docked()
