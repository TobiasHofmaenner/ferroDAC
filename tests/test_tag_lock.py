"""The tag lock (user request #18, 2026-12-14): tags and recordings are locked in
place by default, per machine.

While locked, no tag line or recording span can be dragged or resized on a chart,
a waterfall or a spectrum+waterfall: the drag moves the view instead, a locked
line takes no hover highlight, and a drag that starts on a tag line or a
recording's edge puts "Tags are locked — unlock to move them (right-click ▸ Lock
tags)" in the status bar (in full screen over the panels), and while tags are
unlocked a "🔓 Tags unlocked" chip stays in the status bar.
The tag dialog, the local API and adding tags work either way; photos and emitted
events stay fixed either way. The lock is an app setting of this machine
(``tags/locked``), switched from View ▸ Lock tags, the Events dock's header and
the charts' right-click menus.

The drags here are REAL mouse gestures (press, moves, release on the plot's
viewport), dispatched by pyqtgraph's scene exactly as a user's are.
"""

import gc
import time
import types

import numpy as np
import pytest
from qtpy.QtCore import QEvent, QPointF, Qt
from qtpy.QtGui import QMouseEvent
from qtpy.QtWidgets import QApplication, QMenu

from ferrodac.core.markers import MarkerModel
from ferrodac.core.tag import MEDIA, ORIGIN_DEVICE, RECORDING
from ferrodac.ui._common import app_settings
from ferrodac.ui.taglock import KEY, REFUSED, TagLock, tag_lock

pytestmark = pytest.mark.ui

T0 = 1_700_000_000.0


@pytest.fixture
def lock(qapp):
    """The app's tag lock, locked (the default) at the start and again at the end,
    whatever the test switched; ``lock.refusals`` lists the refusal messages."""
    lk = tag_lock()
    lk.set_locked(True)
    refusals: list = []
    lk.refused.connect(refusals.append)
    lk.refusals = refusals
    try:
        yield lk
    finally:
        lk.refused.disconnect(refusals.append)
        lk.set_locked(True)


# -- real mouse gestures --------------------------------------------------------
@pytest.fixture(autouse=True)
def _every_mouse_move(monkeypatch):
    """pyqtgraph's scene drops a mouse move that follows the last one within 10 ms
    (``mouseRateLimit``); the synthetic gestures here come back to back."""
    import pyqtgraph as pg
    monkeypatch.setitem(pg.CONFIG_OPTIONS, "mouseRateLimit", -1)


def _send(widget, kind, pos, button, buttons):
    ev = QMouseEvent(kind, QPointF(pos), QPointF(widget.mapToGlobal(pos)), button,
                     buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, ev)


def _drag(view, scene_from: QPointF, scene_to: QPointF, steps: int = 8) -> None:
    """A left-button drag on the graphics ``view`` from one scene point to another."""
    vp = view.viewport()
    a = QPointF(view.mapFromScene(scene_from))
    b = QPointF(view.mapFromScene(scene_to))
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    _send(vp, QEvent.Type.MouseMove, a, none, none)            # arrive (hover)
    _send(vp, QEvent.Type.MouseButtonPress, a, left, left)
    for i in range(1, steps + 1):
        p = a + (b - a) * i / steps
        _send(vp, QEvent.Type.MouseMove, p, none, left)
    _send(vp, QEvent.Type.MouseButtonRelease, b, left, none)
    QApplication.processEvents()


def _hover(view, scene_at: QPointF) -> None:
    vp = view.viewport()
    none = Qt.MouseButton.NoButton
    at = QPointF(view.mapFromScene(scene_at))
    _send(vp, QEvent.Type.MouseMove, at + QPointF(0, 1), none, none)
    _send(vp, QEvent.Type.MouseMove, at, none, none)
    QApplication.processEvents()


def _show(qapp, panel):
    panel.resize(640, 420)
    panel.show()
    qapp.processEvents()


# -- the three panels that draw tags ------------------------------------------------
def _chart(qapp, ms):
    """A time chart over [T0, T0+600] with a curve, tags from ``ms``."""
    from ferrodac.ui.panels import ChartPanel
    c = ChartPanel()
    c.add_source("k", types.SimpleNamespace(name="p", label="p", unit="", dtype="float"))
    c.feed([types.SimpleNamespace(key="k", t=T0 + i * 10, value=1.0 + i % 5, status=0)
            for i in range(61)])
    _show(qapp, c)
    c.attach_session(types.SimpleNamespace(), ms)
    vb = c._pi.vb
    vb.setXRange(T0, T0 + 600, padding=0)
    qapp.processEvents()
    c._sync_markers()
    return c, c.plot, vb


def _scan(t, x):
    from ferrodac.core.trace import Trace
    y = np.exp(-((x - 25.0) ** 2) / 20.0) + 1e-3
    return types.SimpleNamespace(key="k", t=t, value=Trace(x=x, y=y), status=0,
                                 partial=False)


def _waterfall(qapp, ms):
    """A waterfall over [T0, T0+600] (time on Y), tags from ``ms``."""
    from ferrodac.ui.panels import WaterfallPanel
    p = WaterfallPanel()
    p.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    p._src_key = "k"
    x = np.linspace(1, 50, 32)
    p.set_window(T0, T0 + 600)
    p.feed([_scan(T0 + i * 30, x) for i in range(21)])
    _show(qapp, p)
    p.attach_session(types.SimpleNamespace(), ms)
    vb = p.plot.getViewBox()
    vb.setRange(xRange=(1, 50), yRange=(T0, T0 + 600), padding=0)
    qapp.processEvents()
    p._sync_markers()
    return p, p.plot, vb


def _specwf(qapp, ms):
    from ferrodac.ui.panels import SpectrumWaterfallPanel
    p = SpectrumWaterfallPanel()
    p.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    x = np.linspace(1, 50, 32)
    p.set_window(T0, T0 + 600)
    p.feed([_scan(T0 + i * 30, x) for i in range(21)])
    _show(qapp, p)
    p.attach_session(types.SimpleNamespace(), ms)
    vb = p.p_wf.getViewBox()
    vb.setRange(xRange=(1, 50), yRange=(T0, T0 + 600), padding=0)
    qapp.processEvents()
    p._sync_markers()
    return p, p.glw, vb


PANELS = {"chart": (_chart, 0), "waterfall": (_waterfall, 1), "specwf": (_specwf, 1)}


def _item(panel, mid):
    entry = panel._marker_lines[mid]
    return entry[0] if isinstance(entry, tuple) else entry


def _at(vb, axis: int, t: float, across: float = 0.5) -> QPointF:
    """The scene point of time ``t`` on the panel's time axis, ``across`` of the way
    along the other axis."""
    (x0, x1), (y0, y1) = vb.viewRange()
    if axis == 0:
        return vb.mapViewToScene(QPointF(t, y0 + across * (y1 - y0)))
    return vb.mapViewToScene(QPointF(x0 + across * (x1 - x0), t))


def _shift(vb, axis: int, seconds: float) -> QPointF:
    """The scene offset of ``seconds`` along the time axis."""
    a = vb.mapViewToScene(QPointF(0.0, 0.0) if axis == 0 else QPointF(0.0, T0))
    b = vb.mapViewToScene(QPointF(seconds, 0.0) if axis == 0 else QPointF(0.0, T0 + seconds))
    return b - a


def _time_range(vb, axis: int):
    return tuple(vb.viewRange()[axis])


def _panned(vb, axis: int, before) -> bool:
    """The view's time range moved by more than a few seconds from ``before``."""
    lo, hi = _time_range(vb, axis)
    return abs(lo - before[0]) > 5.0 and abs(hi - before[1]) > 5.0


def _model():
    ms = MarkerModel()
    tag = ms.add(T0 + 200, label="valve open")
    rec = ms.add(T0 + 300, kind=RECORDING, label="REC")
    ms.update(rec, t_end=T0 + 450)
    return ms, tag, rec


# -- the default and the setting -------------------------------------------------
def test_locked_by_default_and_remembered_on_this_machine(lock):
    s = app_settings()
    s.remove(KEY)                                   # a machine that never chose
    assert TagLock().locked() is True               # locked by default
    seen = []
    lk = TagLock()
    lk.changed.connect(seen.append)
    lk.set_locked(False)
    lk.set_locked(False)                            # no change: no signal, no write
    assert seen == [False]
    assert s.value(KEY, True, type=bool) is False   # an app setting of this machine
    assert TagLock().locked() is False              # ...read back by the next start
    lk.set_locked(True)
    assert TagLock().locked() is True and seen == [False, True]
    assert tag_lock() is tag_lock()                 # one lock for the whole app


@pytest.mark.parametrize("kind", sorted(PANELS))
def test_locked_items_are_not_draggable_and_take_no_hover(qapp, lock, kind):
    make, axis = PANELS[kind]
    ms, tag, rec = _model()
    panel, view, vb = make(qapp, ms)
    try:
        line, region = _item(panel, tag), _item(panel, rec)
        assert not line.movable and not region.movable
        assert all(not edge.movable for edge in region.lines)
        assert line.lock_held and region.lock_held
        assert not line.acceptHoverEvents()          # no hover highlight (move hint)
        _hover(view, _at(vb, axis, T0 + 200))
        assert not line.mouseHovering and line.currentPen is line.pen
        lock.set_locked(False)                       # the same items follow the lock
        assert _item(panel, tag) is line and _item(panel, rec) is region
        assert line.movable and region.movable and not line.lock_held
        assert line.acceptHoverEvents()              # today's hover highlight
        _hover(view, _at(vb, axis, T0 + 200))
        assert line.mouseHovering
        lock.set_locked(True)
        assert not line.movable and not region.movable
        assert not line.mouseHovering                # the highlight does not stick
        # ...nor on a recording's edge, which has a hover highlight of its own
        lock.set_locked(False)
        end = region.lines[1]
        _hover(view, _at(vb, axis, T0 + 450))
        assert end.mouseHovering and end.currentPen is end.hoverPen
        lock.set_locked(True)
        assert not end.movable and not end.acceptHoverEvents()
        assert not end.mouseHovering and end.currentPen is end.pen
        assert not region.mouseHovering
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("kind", sorted(PANELS))
def test_drag_on_a_locked_tag_line_moves_the_view_not_the_tag(qapp, lock, kind):
    make, axis = PANELS[kind]
    ms, tag, _rec = _model()
    panel, view, vb = make(qapp, ms)
    try:
        before = _time_range(vb, axis)
        at = _at(vb, axis, T0 + 200)
        _drag(view, at, at + _shift(vb, axis, 60.0))
        assert ms.get(tag).t == T0 + 200                       # the tag stayed
        assert _item(panel, tag).value() == pytest.approx(T0 + 200)
        assert _panned(vb, axis, before)                       # the view panned
        assert lock.refusals == [REFUSED]                      # and said why, once
        # unlocked: the same gesture moves the tag (today's behaviour)
        lock.set_locked(False)
        vb.setRange(**{"xRange" if axis == 0 else "yRange": before}, padding=0)
        QApplication.processEvents()
        panel._sync_markers()
        at = _at(vb, axis, T0 + 200)
        _drag(view, at, at + _shift(vb, axis, 60.0))
        assert ms.get(tag).t == pytest.approx(T0 + 260, abs=3.0)
        assert lock.refusals == [REFUSED]
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("kind", sorted(PANELS))
def test_locked_recording_cannot_be_resized_or_moved(qapp, lock, kind):
    make, axis = PANELS[kind]
    ms, _tag, rec = _model()
    panel, view, vb = make(qapp, ms)
    try:
        before = _time_range(vb, axis)
        edge = _at(vb, axis, T0 + 450)                         # the end edge
        _drag(view, edge, edge + _shift(vb, axis, 50.0))
        m = ms.get(rec)
        assert (m.t, m.t_end) == (T0 + 300, T0 + 450)          # not resized
        assert lock.refusals == [REFUSED]                      # an edge: says why
        vb.setRange(**{"xRange" if axis == 0 else "yRange": before}, padding=0)
        QApplication.processEvents()
        panel._sync_markers()
        body = _at(vb, axis, T0 + 375)
        _drag(view, body, body + _shift(vb, axis, 40.0))
        m = ms.get(rec)
        assert (m.t, m.t_end) == (T0 + 300, T0 + 450)          # not moved
        assert _panned(vb, axis, before)                       # the view panned
        assert lock.refusals == [REFUSED]                      # a pan inside: no word
        # unlocked: the edge resizes and the body moves the recording, as today
        lock.set_locked(False)
        vb.setRange(**{"xRange" if axis == 0 else "yRange": before}, padding=0)
        QApplication.processEvents()
        panel._sync_markers()
        edge = _at(vb, axis, T0 + 450)
        _drag(view, edge, edge + _shift(vb, axis, 50.0))
        m = ms.get(rec)
        assert m.t == pytest.approx(T0 + 300) and m.t_end == pytest.approx(T0 + 500, abs=3.0)
        body = _at(vb, axis, T0 + 375)
        _drag(view, body, body + _shift(vb, axis, 40.0))
        m = ms.get(rec)
        assert m.t == pytest.approx(T0 + 340, abs=3.0)        # moved, same length
        assert m.t_end == pytest.approx(T0 + 540, abs=4.0)
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("kind", sorted(PANELS))
def test_fixed_tags_stay_fixed_unlocked_and_say_nothing(qapp, lock, kind):
    """A photo and a device's event are fixed facts: never draggable, locked or not,
    and a drag on one says nothing about the lock (unlocking would not help)."""
    make, axis = PANELS[kind]
    ms = MarkerModel()
    photo = ms.add(T0 + 150, kind=MEDIA, label="photo")
    alarm = ms.add(T0 + 250, label="overpressure", origin_kind=ORIGIN_DEVICE)
    panel, view, vb = make(qapp, ms)
    try:
        for unlocked in (False, True):
            lock.set_locked(not unlocked)
            for mid, t in ((photo, T0 + 150), (alarm, T0 + 250)):
                item = _item(panel, mid)
                assert not item.movable and not item.lock_held
                at = _at(vb, axis, t)
                _drag(view, at, at + _shift(vb, axis, 40.0))
                assert ms.get(mid).t == t
        assert lock.refusals == []
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("kind", sorted(PANELS))
def test_a_finished_drag_the_lock_forbids_is_put_back(qapp, lock, kind):
    """A drag already under way when the lock went on (or a stray finished-drag
    signal) never reaches the tag: the item goes back to the tag's time."""
    make, _axis = PANELS[kind]
    ms, tag, rec = _model()
    panel, _view, _vb = make(qapp, ms)
    try:
        line, region = _item(panel, tag), _item(panel, rec)
        line.setValue(T0 + 230)
        line.sigPositionChangeFinished.emit(line)
        region.setRegion((T0 + 320, T0 + 480))          # emits the region's finish
        assert ms.get(tag).t == T0 + 200
        assert (ms.get(rec).t, ms.get(rec).t_end) == (T0 + 300, T0 + 450)
        assert line.value() == pytest.approx(T0 + 200)
        assert region.getRegion() == pytest.approx((T0 + 300, T0 + 450))
    finally:
        panel.deleteLater()


# -- where the lock is switched ------------------------------------------------------
def test_chart_and_waterfall_menus_switch_the_lock(qapp, lock):
    from ferrodac.ui.panels import ChartPanel, SpectrumWaterfallPanel, WaterfallPanel
    from ferrodac.ui.taglock import TIP_LOCKED, TIP_UNLOCKED
    panels = [ChartPanel(), WaterfallPanel(), SpectrumWaterfallPanel()]
    try:
        for panel in panels:
            entry = panel._tag_menu
            entry.refresh()
            assert not entry.lock.isVisible()                # no tags drawn: no lock
            panel.attach_session(types.SimpleNamespace(), MarkerModel())
            entry.refresh()                                  # (the menu's aboutToShow)
            act = entry.lock
            assert act.isVisible() and entry.sep.isVisible()
            assert act.text() == "Lock tags" and act.isCheckable() and act.isChecked()
            assert act.toolTip() == TIP_LOCKED
            act.trigger()                                    # untick: unlocked
            assert not lock.locked()
            entry.refresh()
            assert not act.isChecked() and act.toolTip() == TIP_UNLOCKED
            act.trigger()
            assert lock.locked()
    finally:
        for panel in panels:
            panel.deleteLater()


def test_events_dock_button_shows_and_switches_the_lock(qapp, lock):
    from ferrodac.ui.docks import EventsPanel
    from ferrodac.ui.taglock import TIP_LOCKED, TIP_UNLOCKED
    p = EventsPanel(MarkerModel(), types.SimpleNamespace())
    try:
        b = p._lock_btn
        assert b.isChecked() and b.text() == "🔒 Tags locked" and b.toolTip() == TIP_LOCKED
        b.click()                                            # unlock from the dock
        assert not lock.locked()
        assert not b.isChecked() and b.text() == "🔓 Tags unlocked"
        assert b.toolTip() == TIP_UNLOCKED
        lock.set_locked(True)                                # locked elsewhere: it follows
        assert b.isChecked() and b.text() == "🔒 Tags locked"
    finally:
        p.deleteLater()


# -- the window: View menu, status bar, editing and adding while locked ---------------
def test_window_view_menu_status_bar_and_edits_while_locked(qapp, lock, make_window,
                                                           monkeypatch):
    from ferrodac.ui.docks import _MarkerDialog
    w = make_window()
    act = w.lock_tags_action
    assert act.isCheckable() and act.isChecked() and act.text() == "Lock tags"
    view = [m for m in w.menuBar().findChildren(QMenu) if m.title() == "&View"]
    assert len(view) == 1 and act in view[0].actions()               # View ▸ Lock tags
    act.trigger()
    assert not lock.locked() and w.events_panel._lock_btn.text() == "🔓 Tags unlocked"
    w.events_panel._lock_btn.click()
    assert lock.locked() and act.isChecked()
    # a refused drag: one line in the status bar
    w.statusBar().clearMessage()
    lock.refuse()
    assert w.statusBar().currentMessage() == (      # names the switch every view has
        "Tags are locked — unlock to move them (right-click ▸ Lock tags)")
    assert not w.statusBar().isHidden() and w._fs_note is None    # no pill outside
    # locked: the tag dialog still edits, and new tags are still added
    markers = w.dashboard.markers
    mid = markers.add(time.time() - 60.0, label="before")

    def fake_exec(self):
        self._label.setText("after")
        return 1
    monkeypatch.setattr(_MarkerDialog, "exec", fake_exec)
    w.events_panel._edit(mid)
    assert markers.get(mid).label == "after"
    n = len(markers.all())
    w._add_tag()                                                    # ＋ Tag
    assert len(markers.all()) == n + 1
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    chart.on_add_tag(time.time() - 30.0)                            # right-click ▸ Add tag at
    assert len(markers.all()) == n + 2
    assert lock.locked()


def test_local_api_edits_and_adds_tags_while_locked(lock, control_surface):
    w, s = control_surface
    assert lock.locked()
    mid = w.dashboard.markers.add(1000.0, label="old")
    out = s.dispatch("tag.update", {"id": mid, "label": "new", "comment": "c"},
                     scope="control")
    assert out["label"] == "new" and w.dashboard.markers.get(mid).comment == "c"
    added = s.dispatch("tag.add", {"label": "from the API"}, scope="control")
    assert w.dashboard.markers.get(added["id"]).label == "from the API"


def test_a_closed_window_leaves_the_lock_working(qapp, lock, make_window):
    """The lock outlives every window: one closed and deleted no longer hears it."""
    from ferrodac.ui.panels import ChartPanel

    def receivers():
        return (lock.receivers("2refused(QString)"), lock.receivers("2changed(bool)"))

    def flush():
        """Delete what earlier tests left to deleteLater (processEvents never runs
        deferred deletes), so the count is the same whatever ran before."""
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    flush()
    before = receivers()
    w = make_window()
    assert receivers() > before                         # the window, its dock, its chart
    w.close()
    w.deleteLater()
    flush()
    assert receivers() == before                        # gone with the window
    lock.refuse()
    lock.set_locked(False)
    c = ChartPanel()
    try:
        ms, tag, _rec = _model()
        c.attach_session(types.SimpleNamespace(), ms)
        assert _item(c, tag).movable
    finally:
        c.deleteLater()


def test_the_timeline_offers_no_tag_drag(qapp, lock, make_window):
    """The Timeline draws photos as fixed marks and has no other tag item: nothing
    there can move a tag, locked or not (its blue window is the time selection)."""
    w = make_window()
    w.dashboard.markers.add(time.time() - 120.0, kind=MEDIA, label="photo")
    w.dashboard.markers.add(time.time() - 90.0, label="note")
    w._open_timeline()
    qapp.processEvents()
    win = w._timeline_win
    lock.set_locked(False)
    win._sync_media_marks()
    marks = win.ribbon._media_lines
    assert len(marks) == 1 and not marks[0].movable
    w.close()


# -- review fixes: the unlocked chip, full screen, the Events header, the samples tip ---
def test_status_bar_chip_shows_while_unlocked_and_a_click_locks(qapp, lock, make_window):
    """An unlock is remembered across restarts; the status bar keeps it in sight
    with an amber chip (none while locked), and a click on the chip locks again."""
    from ferrodac.ui.taglock import CHIP_TEXT, CHIP_TIP
    w = make_window()
    w.resize(1000, 700)
    w.show()
    qapp.processEvents()
    chip = w.tag_lock_chip
    assert chip.parent() is not None and w.statusBar().isAncestorOf(chip)
    assert not chip.isVisible()                                  # locked: no chip
    w.lock_tags_action.trigger()                                 # View ▸ Lock tags off
    qapp.processEvents()
    assert chip.isVisible() and chip.text() == CHIP_TEXT == "🔓 Tags unlocked"
    assert chip.toolTip() == CHIP_TIP and "Click to lock" in chip.toolTip()
    chip.click()
    assert lock.locked() and not chip.isVisible()
    assert w.lock_tags_action.isChecked()
    lock.set_locked(False)                                       # a restart, unlocked:
    w2 = make_window()                                           # the chip from the start
    w2.show()
    qapp.processEvents()
    assert w2.tag_lock_chip.isVisible() and chip.isVisible()


def test_a_refused_drag_in_full_screen_shows_over_the_panels(qapp, lock, make_window):
    """Full screen hides the status bar; a refused drag still says why, in a pill
    over the panels that goes away by itself and when full screen ends."""
    from ferrodac.ui.taglock import REFUSED_MS
    w = make_window()
    try:
        w.resize(1000, 700)
        w.show()
        qapp.processEvents()
        w._set_fullscreen(True)
        qapp.processEvents()
        assert not w.statusBar().isVisible()
        lock.refuse()
        note = w._fs_note
        assert note is not None and note.isVisible() and note.text() == REFUSED
        assert note.parent() is w.workspace
        assert w.workspace.rect().contains(note.geometry())          # on screen
        assert note.geometry().bottom() > w.workspace.height() // 2  # low, not over the hint
        assert w._fs_note_timer.isActive() and w._fs_note_timer.interval() == REFUSED_MS
        w._fs_note_timer.timeout.emit()                              # the time is up
        assert not note.isVisible()
        lock.refuse()
        assert note.isVisible()
        w._set_fullscreen(False)                                     # the bar is back
        assert not note.isVisible() and w.statusBar().isVisible()
        assert w.statusBar().currentMessage() == REFUSED
    finally:
        w.close()


def _theme_qss() -> str:
    """The app's dark-theme style sheet (app.apply_dark_theme), without applying it
    to the test session's QApplication."""
    from ferrodac.ui.app import apply_dark_theme
    got: list = []
    fake = types.SimpleNamespace(setStyle=lambda *_a: None,
                                 styleHints=lambda: types.SimpleNamespace(),
                                 setPalette=lambda *_a: None, setStyleSheet=got.append)
    apply_dark_theme(fake)
    return got[0]


def test_events_lock_button_fits_beside_hidden_and_looks_like_a_button(qapp, lock):
    """With "Hidden (N)" in the header the lock is the padlock alone, so the header
    stays within the dock's 280 px minimum even with large counts; and locked or
    not it is drawn as a button, like "Hidden (N)" beside it."""
    from qtpy.QtWidgets import QVBoxLayout, QWidget
    from ferrodac.ui.docks import EventsPanel
    from ferrodac.ui.taglock import TIP_LOCKED, TIP_UNLOCKED
    ms = MarkerModel()
    mid = ms.add(T0 + 10, label="a")
    ms.add(T0 + 20, label="b")
    host = QWidget()
    host.setStyleSheet(_theme_qss())                     # the app's look, on this host only
    clock = types.SimpleNamespace(rel=lambda t: t - T0)
    QVBoxLayout(host).addWidget(p := EventsPanel(ms, clock))
    try:
        host.resize(320, 500)
        host.show()
        qapp.processEvents()
        b = p._lock_btn
        assert p._hidden_btn.isHidden() and b.text() == "🔒 Tags locked"
        ms.set_hidden(mid)
        p._refresh()
        qapp.processEvents()
        assert not p._hidden_btn.isHidden()
        assert b.text() == "🔒" and b.toolTip() == TIP_LOCKED       # the padlock alone
        p._label.setText("Events  (1234/5678)")                       # a busy bench
        p._hidden_btn.setText("Hidden (4444)")
        assert p.minimumSizeHint().width() <= 280
        lock.set_locked(False)
        assert b.text() == "🔓" and b.toolTip() == TIP_UNLOCKED
        assert p.minimumSizeHint().width() <= 280

        def fill(btn):                                   # the box, left of the text
            img = btn.grab().toImage()
            return img.pixelColor(2, img.height() // 2).name()
        qapp.processEvents()
        box = fill(p._hidden_btn)
        assert box == "#222b3a"                          # the theme's button box
        assert fill(b) == box                            # unlocked: the same box
        lock.set_locked(True)
        qapp.processEvents()
        assert b.isChecked() and fill(b) == box          # locked (checked): still it
        ms.set_hidden(mid, False)
        p._refresh()
        assert p._hidden_btn.isHidden() and b.text() == "🔒 Tags locked"
    finally:
        host.deleteLater()


def test_sample_chooser_tip_says_to_unlock_before_dragging_a_span(qapp, lock,
                                                                 make_window):
    """The Sample chooser's tip tells how to fix a switch made late; with tags
    locked by default it says to unlock them first, and where."""
    tip = make_window().sample_chooser.combo.toolTip()
    assert "unlock tags" in tip and "Lock tags" in tip and "drag the span's edge" in tip
