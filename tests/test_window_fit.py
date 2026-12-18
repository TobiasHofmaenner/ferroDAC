"""The main window fits a small screen (user report 2026-12-18, DESIGN §14).

"It is currently not possible to change the height of the main window below a
certain value; the bottom is cut off when not maximised." The window's minimum
height was its tool docks' minimum heights added up (Events alone 223 px), so
with docks stacked it was taller than a laptop screen. Every tool dock now goes
down to its title bar and about one row and scrolls its content below that
(SqueezeScroll); at a normal size nothing about the docks changes. A window
geometry restored from a session saved on a bigger screen, or un-maximised to
it, is fitted onto the screen it lands on (MainWindow.fit_to_screen).

Offscreen Qt, a real MainWindow from the root conftest's make_window factory. The
offscreen screen is 800 x 800; a smaller one is faked by patching
QScreen.availableGeometry, which is what the app asks.
"""

import sys
import time
from itertools import pairwise

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui

# menu bar + tool bar + status bar, and the most a squeezed tool dock may take
CHROME = 22 + 32 + 30
DOCK_MAX = 80
TOOL_DOCKS = {"SourcesDock", "SinksDock", "EventsDock", "RequestsDock", "DocsDock",
              "NavigatorDock", "ProceduresDock", "LogDock", "PlayerDock"}


def _pump(qapp, ms=60, cond=None):
    end = time.time() + ms / 1000
    while time.time() < end:
        qapp.processEvents()
        if cond is not None and cond():
            break
        time.sleep(0.002)
    qapp.processEvents()


def _shown(qapp, make_window, size=(1400, 900), **kw):
    w = make_window(**kw)
    w.resize(*size)
    w.show()
    _pump(qapp, 150)
    return w


def _no_docs_view(monkeypatch):
    """The Docs dock without QtWebEngine: its placeholder text, no Chromium."""
    monkeypatch.setitem(sys.modules, "ferrodac.ui.docs", None)


def _stack_all(qapp, w):
    """Every tool dock shown, one under the other in the right dock area."""
    from qtpy.QtCore import Qt
    docks = w._outer_docks()
    for d in docks:
        w.removeDockWidget(d)
    for d in docks:
        w.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, d, Qt.Orientation.Vertical)
        d.show()
    _pump(qapp, 150)
    return docks


def _fake_screen(monkeypatch, rect):
    from qtpy.QtGui import QScreen
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: rect)


def _restart(qapp, make_window, app_dir):
    """The entry point's order: construct, show(), the restore runs on the first
    event-loop turn (_init_session_persistence → _restore_and_enable_autosave)."""
    w = make_window(app_dir=app_dir)
    w.show()
    _pump(qapp, 2000, lambda: w._autosave_on)
    _pump(qapp, 100)
    return w


# -- the docks squeeze -------------------------------------------------------------

def test_every_tool_dock_squeezes_to_its_title_and_a_row(qapp, make_window, monkeypatch):
    """Each of the main window's tool docks (all of them, so a new one is not
    forgotten) can be as low as its title bar and about one row."""
    _no_docs_view(monkeypatch)
    w = _shown(qapp, make_window)
    w._open_docs()                                   # its placeholder, built on show
    _pump(qapp, 50)
    docks = {d.objectName(): d for d in w._outer_docks()}
    assert TOOL_DOCKS - {"PlayerDock"} <= set(docks)
    assert w.docs_dock.widget() is not None          # the placeholder is in
    tall = {n: d.minimumSizeHint().height() for n, d in docks.items()
            if d.minimumSizeHint().height() > DOCK_MAX}
    assert tall == {}, tall


def test_the_default_layout_goes_short_and_a_resize_takes_effect(qapp, make_window):
    w = _shown(qapp, make_window)
    least = w.minimumSizeHint().height()
    assert least <= 400, least
    w.resize(1400, 200)
    _pump(qapp, 100)
    assert w.height() == max(least, w.minimumHeight()) <= 400


def test_all_docks_stacked_still_fit_a_laptop_screen(qapp, make_window, monkeypatch):
    """The user's case: docks stacked in one area add their minimums up."""
    _no_docs_view(monkeypatch)
    w = _shown(qapp, make_window)
    docks = _stack_all(qapp, w)
    shown = [d for d in docks if d.isVisible()]
    assert {d.objectName() for d in shown} >= TOOL_DOCKS - {"PlayerDock"}
    bound = CHROME + len(shown) * DOCK_MAX
    assert w.minimumSizeHint().height() <= bound, (w.minimumSizeHint(), bound)
    w.resize(1400, 300)
    _pump(qapp, 100)
    assert w.height() <= bound
    for d in shown:                                  # each squeezed, none overlapping
        assert d.height() <= DOCK_MAX, (d.objectName(), d.height())
    rects = sorted((d.geometry().top(), d.geometry().bottom(), d.objectName())
                   for d in shown)
    for (_, bottom, a), (top, _, b) in pairwise(rects):
        assert bottom < top, (a, b)


def test_a_squeezed_dock_scrolls_and_a_normal_one_looks_as_before(qapp, make_window):
    """Squeezed, a dock's content keeps its own minimum and scrolls (nothing laid
    over anything); at a normal size there is no scroll bar, no frame, no
    background, no tab stop of its own, and the content fills the dock."""
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QFrame

    from ferrodac.ui.windowfit import SqueezeScroll
    w = _shown(qapp, make_window)
    w.events_dock.raise_()
    _pump(qapp, 100)
    scrolls = {d.objectName(): d.widget() for d in w._outer_docks()
               if isinstance(d.widget(), SqueezeScroll)}
    assert set(scrolls) >= {"SourcesDock", "SinksDock", "EventsDock", "RequestsDock",
                            "NavigatorDock", "ProceduresDock", "LogDock"}
    for name, s in scrolls.items():
        assert s.frameShape() == QFrame.Shape.NoFrame, name
        assert s.focusPolicy() == Qt.FocusPolicy.NoFocus, name
        assert not s.viewport().autoFillBackground(), name
        assert not s.widget().autoFillBackground(), name
    events = scrolls["EventsDock"]
    assert not events.verticalScrollBar().isVisible()
    assert events.widget().size() == events.viewport().size()
    assert events.sizeHint() == w.events_panel.sizeHint()
    assert events.minimumSizeHint().width() == w.events_panel.minimumSizeHint().width()

    w.resize(1400, 200)
    _pump(qapp, 150)
    panel = w.events_panel
    assert events.verticalScrollBar().isVisible()
    assert events.verticalScrollBar().maximum() > 0
    assert panel.height() >= panel.minimumSizeHint().height()   # laid out whole


def test_the_panels_are_still_the_docks_content(qapp, make_window):
    """The code that reaches a dock's content finds the same panel inside it."""
    w = _shown(qapp, make_window)
    for dock, panel in ((w.sources_dock, w.sources_panel), (w.sinks_dock, w.sinks_panel),
                        (w.events_dock, w.events_panel),
                        (w.requests_dock, w.requests_panel),
                        (w.navigator_dock, w.navigator),
                        (w.procedures_dock, w.procedures_panel),
                        (w.log_dock, w.log_panel)):
        assert dock.widget().widget() is panel, dock.objectName()
        assert dock.isAncestorOf(panel) and panel.window() is w


def test_a_fresh_start_shows_the_log_unsqueezed(qapp, make_window, tmp_path):
    """The fresh start's Player/Log strip is as tall as before: _slim_bottom_dock
    pulls it to the Log's size hint, never below the Log's own minimum (the dock
    could go lower now and would scroll)."""
    from ferrodac.ui.windowfit import unsqueezed_height
    w = make_window(app_dir=tmp_path / "fresh")
    if getattr(w, "player_dock", None) is None:
        pytest.skip("no Player dock (durable store unavailable)")
    w.resize(1400, 900)
    w.show()
    _pump(qapp, 300)
    assert w.player_dock.height() >= unsqueezed_height(w.log_dock) \
        > w.log_dock.minimumSizeHint().height()
    w.log_dock.raise_()
    _pump(qapp, 100)
    assert not w.log_dock.widget().verticalScrollBar().isVisible()


# -- the window fits the screen ----------------------------------------------------

def test_fit_rect():
    from qtpy.QtCore import QRect, QSize

    from ferrodac.ui.windowfit import fit_rect
    area = QRect(0, 0, 1366, 728)                    # a laptop, minus its task bar
    frame = (4, 30, 4, 4)
    fits = QRect(100, 80, 900, 600)
    assert fit_rect(fits, area, frame) == fits
    # saved on a 1920 x 1200 screen: shrunk to the area, the title bar on it
    assert fit_rect(QRect(300, 200, 1600, 1000), area, frame) == QRect(4, 30, 1358, 694)
    # small enough but hanging off the bottom right: moved, not shrunk
    assert fit_rect(QRect(900, 500, 800, 600), area, frame) == QRect(562, 124, 800, 600)
    # left of / above the screen (a monitor that was there): back on it
    assert fit_rect(QRect(-900, -400, 800, 600), area, frame) == QRect(4, 30, 800, 600)
    # never below the window's minimum: the title bar stays on the screen
    got = fit_rect(QRect(0, 0, 1600, 1000), QRect(0, 0, 800, 300), frame, QSize(677, 301))
    assert got == QRect(4, 30, 792, 301)


def test_a_restored_window_too_big_for_this_screen_is_fitted_onto_it(
        qapp, make_window, monkeypatch, tmp_path):
    """A session saved on a bigger screen, restored on a laptop (here: a screen
    faked to 760 x 460 at an offset): the window comes up inside the screen's
    available area, title bar on it, and as tall as the area allows."""
    from qtpy.QtCore import QRect
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.resize(780, 740)
    w.move(20, 40)
    w.show()
    _pump(qapp, 150)
    w.close()                                        # closeEvent saves the session
    area = QRect(10, 20, 760, 460)
    _fake_screen(monkeypatch, area)
    w2 = _restart(qapp, make_window, app_dir)
    assert w2._window_restored
    frame = w2.frameGeometry()
    assert area.contains(frame), (frame, area)
    assert frame.height() == area.height()           # as tall as there is room for
    assert w2.geometry().top() > area.top()          # the title bar on the screen


def test_unmaximising_fits_the_window_onto_the_screen(qapp, make_window, monkeypatch):
    """Un-maximised on a smaller screen than its normal size was made on (moved
    across screens maximised): fitted a turn after the state change."""
    from qtpy.QtCore import QRect
    w = _shown(qapp, make_window, size=(780, 740))
    w.move(20, 40)
    _pump(qapp, 50)
    w.showMaximized()
    _pump(qapp, 100)
    assert w.isMaximized()
    area = QRect(0, 0, 760, 460)
    _fake_screen(monkeypatch, area)
    w.showNormal()
    _pump(qapp, 150)
    assert area.contains(w.frameGeometry()), (w.frameGeometry(), area)


def test_maximised_and_full_screen_are_left_alone(qapp, make_window, monkeypatch):
    """A maximised window, the F11 workspace and its way back are not touched by
    the fit: the window manager sizes those."""
    from qtpy.QtCore import QRect
    w = _shown(qapp, make_window, size=(780, 740))
    w.showMaximized()
    _pump(qapp, 100)
    _fake_screen(monkeypatch, QRect(0, 0, 760, 460))
    geo = w.geometry()
    assert not w.fit_to_screen()
    assert w.geometry() == geo and w.isMaximized()
    monkeypatch.undo()
    w.showNormal()
    _pump(qapp, 100)
    w._set_fullscreen(True)
    _pump(qapp, 100)
    _fake_screen(monkeypatch, QRect(0, 0, 760, 460))
    geo = w.geometry()
    assert not w.fit_to_screen()
    assert w.geometry() == geo
    w._set_fullscreen(False)
    _pump(qapp, 100)
    assert w._fullscreen is None


def test_the_first_run_size_is_fitted_without_placing_the_window(
        qapp, make_window, monkeypatch):
    """The entry point fits the constructor's 1320 x 840 before show(): smaller,
    but not moved, so the window manager still places it."""
    from qtpy.QtCore import QRect, Qt
    w = make_window()
    assert not w.isVisible() and w.size().toTuple() == (1320, 840)
    area = QRect(0, 0, 1366, 728)
    _fake_screen(monkeypatch, area)
    assert w.fit_to_screen()
    assert w.width() == 1320 and w.height() < area.height()
    assert not w.testAttribute(Qt.WidgetAttribute.WA_Moved)
    assert not w.fit_to_screen()                     # fitted: nothing more to do
