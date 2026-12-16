"""The Timeline ribbon with many channels (request #21, 2026-12-14).

The rows used to be sized to fit the ribbon's height, so 60 channels squeezed
into ~2 px each and their names, drawn over the bars, piled onto each other.
Now every row keeps a fixed height (Ribbon.ROW_PX) and the rows scroll when they
do not fit; the names sit in a column left of the bars; the splitter can no
longer squeeze the ribbon to nothing; and a search box over the channel list
narrows the list and the ribbon (a view filter: the project's curation, the
lens and the checked previews stay as they are).
"""

import json
import time

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

from qtpy import QtCore, QtWidgets  # noqa: E402

from ferrodac.store.replay import TimeContext  # noqa: E402

_DEVICES = [("tpg256a-1", "TPG 256A", "Pressure CH{}"),
            ("lsa31-24281", "LSA 3.1", "Leak rate {}"),
            ("nxds-a", "Edwards nXDS", "Motor current {}"),
            ("simgauge-a", "Sim Gauge A", "ch{}"),
            ("modbus-temp", "Modbus Temp", "Temperature T{}")]


_READABLE_PX = 18           # a row a name can still be read in


def _channels(n):
    """n channels over five devices: keys, {key: display name}, coverage."""
    now = time.time()
    keys, names, cover = [], {}, {}
    for i in range(n):
        dev_id, dev, chan = _DEVICES[i % len(_DEVICES)]
        j = i // len(_DEVICES) + 1
        key = f"{dev_id}/ch{j}"
        keys.append(key)
        names[key] = f"{chan.format(j)} · {dev}"
        cover[key] = [(now - 3000.0 + 10 * i, now - 1000.0), (now - 600.0, now)]
    return keys, names, cover


class _Resolver:
    def __init__(self, cover):
        self.cover = cover
        self.coverage_calls = 0

    def coverage(self, series, local_only=False):
        self.coverage_calls += 1
        return list(self.cover.get(series, []))

    def source_dtype(self, series):
        return "scalar"

    def query(self, series, t0, t1, max_points=2000):
        return np.array([t0, t1]), np.array([1.0, 2.0])


class _Store:
    def __init__(self, keys):
        self.keys = list(keys)

    def sources(self):
        return list(self.keys)


@pytest.fixture(autouse=True)
def _fresh_timeline_state(qapp):
    """The tests share one settings file: no search text may leak in or out."""
    from ferrodac.ui._common import app_settings
    app_settings().remove("timeline/state")
    yield
    app_settings().remove("timeline/state")


def _pump(qapp, cond=lambda: True, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def _open(qapp, n, size=(1100, 720), lens=None):
    from ferrodac.ui.timeline import TimelineWindow
    keys, names, cover = _channels(n)
    resolver = _Resolver(cover)
    win = TimelineWindow(resolver, _Store(keys), TimeContext(), names=names,
                         lens_fn=(lambda: lens) if lens is not None else None)
    win.resize(*size)
    win.show()
    _pump(qapp, timeout=0.2)
    return win, keys, names, resolver


def _ribbon(qapp, n, size=(800, 300), names=None):
    from ferrodac.ui.timeline import Ribbon
    keys, auto, cover = _channels(n)
    r = Ribbon(keys, cover, time.time() - 3600, time.time(), names=names or auto)
    r.resize(*size)
    r.show()
    _pump(qapp, timeout=0.2)
    return r, keys


def _pitch(ribbon) -> float:
    """Pixels per row as drawn: the plot's height over its y span in rows."""
    vb = ribbon.getPlotItem().getViewBox()
    lo, hi = vb.viewRange()[1]
    return vb.height() / (hi - lo)


def _search(qapp, win, text):
    win._search.setText(text)
    _pump(qapp, lambda: not win._search_timer.isActive())   # typing settled
    qapp.processEvents()


def _list_shown(win):
    lst = win._src_list
    return [lst.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
            for i in range(lst.count()) if not lst.item(i).isHidden()]


def _list_ticked(win):
    lst = win._src_list
    return [lst.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
            for i in range(lst.count())
            if lst.item(i).checkState() == QtCore.Qt.CheckState.Checked]


def _untick_all(win):
    lst = win._src_list
    for i in range(lst.count()):
        lst.item(i).setCheckState(QtCore.Qt.CheckState.Unchecked)


def _wheel(qapp, ribbon, pos, dx=0, dy=0):
    """A real wheel turn at viewport point `pos`, as a mouse or touchpad sends it
    (dy: up/down, dx: sideways; 120 = one notch)."""
    from qtpy import QtGui
    vp = ribbon.viewport()
    ev = QtGui.QWheelEvent(QtCore.QPointF(pos), QtCore.QPointF(vp.mapToGlobal(pos)),
                           QtCore.QPoint(0, 0), QtCore.QPoint(dx, dy),
                           QtCore.Qt.MouseButton.NoButton,
                           QtCore.Qt.KeyboardModifier.NoModifier,
                           QtCore.Qt.ScrollPhase.NoScrollPhase, False)
    QtWidgets.QApplication.sendEvent(vp, ev)
    _pump(qapp, timeout=0.05)


class _Click:
    """A scene mouse click (what pyqtgraph's sigMouseClicked hands out)."""

    def __init__(self, pos, button, double=False):
        self._p, self._b, self._d = pos, button, double

    def button(self):
        return self._b

    def double(self):
        return self._d

    def scenePos(self):
        return self._p

    def screenPos(self):
        return QtCore.QPointF(0, 0)

    def accept(self):
        pass


# -- fixed row height + scrolling ------------------------------------------------

def _as_drawn(r, name: str) -> str:
    """``name`` as the ribbon's name column draws it NOW: cut to the column's width
    with the gutter's own font (``timeline._fit_name``). The column's font and width
    differ between machines (CI runners lack the desktop fonts), so a test compares
    names as drawn, never assumes a full name fits."""
    from qtpy import QtGui
    from ferrodac.ui.timeline import _fit_name
    g = r._gutter
    b = g._frame()[0]
    w = max(1, int(b.width()) - 2 * g._PAD)
    return _fit_name(QtGui.QFontMetrics(g.font()), name, w)


@pytest.mark.ui
def test_sixty_channels_keep_readable_rows_and_scroll(qapp):
    """60 channels in a normal-size Timeline: every row is ROW_PX high (used to be
    ~2 px), and a scroll bar beside the ribbon reaches the rows that don't fit."""
    from ferrodac.ui.timeline import Ribbon
    win, keys, _names, _r = _open(qapp, 60)
    try:
        assert _pitch(win.ribbon) >= _READABLE_PX      # used to be ~2 px a row
        assert _pitch(win.ribbon) == pytest.approx(Ribbon.ROW_PX, abs=0.5)
        assert win.ribbon.vbar.isVisible()
        assert win.ribbon.vbar.maximum() > 0
        shown = win.ribbon.gutter_names()
        assert 3 <= len(shown) < 60                    # a page of rows, not all 60
    finally:
        win.close()


@pytest.mark.ui
def test_few_channels_keep_the_same_row_height_and_no_scroll_bar(qapp):
    """5 channels in a tall ribbon: rows keep ROW_PX (they used to stretch to fill
    the height), sit at the top, and no scroll bar shows."""
    from ferrodac.ui.timeline import Ribbon
    r, keys = _ribbon(qapp, 5, size=(800, 400))
    assert _pitch(r) < 2 * _READABLE_PX               # used to stretch to ~65 px
    assert _pitch(r) == pytest.approx(Ribbon.ROW_PX, abs=0.5)
    assert r.getPlotItem().getViewBox().viewRange()[1][1] == pytest.approx(5.0)  # top row first
    assert not r.vbar.isVisible()
    assert len(r.gutter_names()) == 5
    r.close()


@pytest.mark.ui
def test_scrolling_reaches_every_row_at_the_same_height(qapp):
    from ferrodac.ui.timeline import Ribbon
    r, keys = _ribbon(qapp, 60, size=(800, 300))
    names = r._names
    first, last = _as_drawn(r, names[keys[0]]), _as_drawn(r, names[keys[-1]])
    assert r.vbar.isVisible() and r.vbar.value() == 0
    assert r.gutter_names()[0] == first and last not in r.gutter_names()
    r.vbar.setValue(r.vbar.maximum())                  # scroll to the end
    assert last in r.gutter_names() and first not in r.gutter_names()
    lo, hi = r.getPlotItem().getViewBox().viewRange()[1]
    assert lo <= 0.15 and hi > 0.65                     # the bottom row's bar in view
    assert _pitch(r) == pytest.approx(Ribbon.ROW_PX, abs=0.5)
    r.scroll_to_top()
    assert r.vbar.value() == 0 and r.gutter_names()[0] == first


@pytest.mark.ui
def test_wheel_over_the_names_scrolls_rows(qapp):
    """A real wheel turn over the names scrolls the rows (3 per notch) and leaves
    time alone; over the bars it still zooms time (the ribbon's existing gesture)
    and leaves the rows alone; a sideways swipe over the names (tilt wheel,
    touchpad) scrolls nothing."""
    r, _keys = _ribbon(qapp, 60, size=(800, 300))
    vb = r.getPlotItem().getViewBox()
    names_pt = r.mapFromScene(r._gutter.sceneBoundingRect().center())
    bars_pt = r.mapFromScene(vb.sceneBoundingRect().center())
    step = r.vbar.singleStep()                          # one row
    assert step == round(_pitch(r))
    x_before = vb.viewRange()[0]
    same_time = pytest.approx(x_before, rel=0, abs=1e-3)   # epoch s: no rel slack
    _wheel(qapp, r, names_pt, dy=-120)                  # one notch down
    assert r.vbar.value() == 3 * step
    assert vb.viewRange()[0] == same_time
    _wheel(qapp, r, names_pt, dx=-120)                  # sideways: no row scroll
    assert r.vbar.value() == 3 * step
    assert vb.viewRange()[0] == same_time
    _wheel(qapp, r, names_pt, dy=+240)                  # back up past the top
    assert r.vbar.value() == 0
    _wheel(qapp, r, bars_pt, dy=-120)                   # over the bars: time zoom
    assert r.vbar.value() == 0
    x0, x1 = vb.viewRange()[0]
    assert abs((x1 - x0) - (x_before[1] - x_before[0])) > 1.0
    r.close()


@pytest.mark.ui
def test_rows_grow_with_a_larger_font(qapp):
    """A lab PC with a large (accessibility) font: a row stays a name's height plus
    some air, so neighbouring names never touch (22 px is the least)."""
    from qtpy import QtGui
    old = QtWidgets.QApplication.font()
    big = QtGui.QFont(old)
    big.setPixelSize(28)
    QtWidgets.QApplication.setFont(big)
    try:
        r, _keys = _ribbon(qapp, 30, size=(800, 300))
        text_h = QtGui.QFontMetrics(r._gutter.font()).height()
        assert text_h >= 28
        assert _pitch(r) >= text_h + 2                  # used to stay at 22 px
        assert r.vbar.singleStep() == round(_pitch(r))
        r.close()
    finally:
        QtWidgets.QApplication.setFont(old)


@pytest.mark.ui
def test_the_scroll_bar_runs_beside_the_rows_not_the_time_axis(qapp):
    """The row scroll bar spans the rows' height only: it ends where the time axis
    under the rows begins."""
    win, _keys, _names, _r = _open(qapp, 60)
    try:
        r = win.ribbon
        assert r.vbar.isVisible()
        plot = r.mapFromScene(
            r.getPlotItem().getViewBox().sceneBoundingRect()).boundingRect()
        top = r.vbar.mapTo(win, QtCore.QPoint(0, 0)).y() - r.mapTo(
            win, QtCore.QPoint(0, 0)).y()
        assert abs(top - plot.top()) <= 2
        assert abs(top + r.vbar.height() - (plot.bottom() + 1)) <= 2
    finally:
        win.close()


@pytest.mark.ui
def test_camera_lanes_scroll_with_the_rows(qapp):
    from ferrodac.ui.timeline import Ribbon
    now = time.time()
    keys = [f"dev/s{i}" for i in range(20)]
    r = Ribbon(keys, {}, now - 600, now, names={"camA/frame": "Bench"},
               cameras=["camA"], video_cover={"camA": [(now - 300, now)]})
    r.resize(800, 250)
    r.show()
    _pump(qapp, timeout=0.2)
    assert _pitch(r) == pytest.approx(Ribbon.ROW_PX, abs=0.5)
    r.vbar.setValue(r.vbar.maximum())
    assert r.gutter_names()[-1].startswith("📷 Bench")  # the lane is the last row
    r.close()


# -- names beside the bars ------------------------------------------------------

@pytest.mark.ui
def test_names_sit_left_of_the_bars_never_over_them(qapp):
    import pyqtgraph as pg
    long = "Turbo pump bearing temperature, rear flange · Edwards nXDS 15i"
    keys, names, _cover = _channels(5)
    names[keys[0]] = long
    r, _ = _ribbon(qapp, 5, names=names)
    vb = r.getPlotItem().getViewBox()
    assert not [it for it in vb.addedItems if isinstance(it, pg.TextItem)]   # none in the plot
    assert r._gutter.geometry().right() <= vb.geometry().left() + 1
    shown = r.gutter_names()
    assert "…" in shown[0] and shown[0] != long         # cut to the column's width
    assert shown[1:] == [_as_drawn(r, names[k]) for k in keys[1:]]   # the rest as they fit
    # hovering the cut name shows it in full, with its source id
    g = r._gutter
    b = g.mapRectFromParent(g.geometry())
    lo, hi = g.range
    y_top = b.top() + (hi - (len(keys) - 1 + 0.4)) / (hi - lo) * b.height()

    class _Hover:
        def isExit(self):
            return False

        def pos(self):
            return QtCore.QPointF(b.center().x(), y_top)

    g.hoverEvent(_Hover())
    assert g.toolTip() == f"{long}\n{keys[0]}"
    r.close()


@pytest.mark.ui
def test_long_names_keep_the_part_that_tells_them_apart(qapp):
    """Names that share a long start stay told apart in the name column: the
    device part is cut first, then the middle of the channel's name, so the
    channel number at its end stays readable (cutting at the end showed eight
    identical "Bearing temperature rear flang…")."""
    from ferrodac.ui.timeline import Ribbon
    now = time.time()
    keys = [f"hipace/ch{i}" for i in range(1, 9)]
    names = {k: f"Bearing temperature rear flange {i} · Pfeiffer HiPace 80 "
                f"turbo pump" for i, k in enumerate(keys, 1)}
    keys.append("tpg/ch1")
    names["tpg/ch1"] = "Pressure CH1 · Pfeiffer TPG 256A MaxiGauge controller"
    r = Ribbon(keys, {}, now - 600, now, names=names)
    r.resize(800, 300)
    r.show()
    _pump(qapp, timeout=0.2)
    shown = r.gutter_names()
    assert len(set(shown)) == len(keys)                 # every row told apart
    for i, text in enumerate(shown[:8], 1):
        assert text != names[keys[i - 1]] and text.endswith(f" {i}")
    assert shown[8].startswith("Pressure CH1 · ") and shown[8].endswith("…")
    r.close()


@pytest.mark.ui
def test_clicks_on_the_names_pick_no_time(qapp):
    """A right-click or double-click on the name column must not read a time off
    the plot (it lies left of the visible span); over the bars they still work."""
    from ferrodac.ui.timeline import _TagMenu
    r, _ = _ribbon(qapp, 5)
    owner = type("Owner", (), {"on_add_tag": lambda self, t: None})()
    tm = _TagMenu(r, owner)
    asked, centred = [], []
    tm.menu = lambda t: asked.append(t)                  # record; shows nothing
    r.recenter.connect(centred.append)
    gutter_pt = r.getAxis("left").sceneBoundingRect().center()   # the name column
    plot_pt = r.getPlotItem().getViewBox().sceneBoundingRect().center()
    right = QtCore.Qt.MouseButton.RightButton
    left = QtCore.Qt.MouseButton.LeftButton
    tm._click(_Click(gutter_pt, right))
    r._click(_Click(gutter_pt, left, double=True))
    assert asked == [] and centred == []
    tm._click(_Click(plot_pt, right))
    r._click(_Click(plot_pt, left, double=True))
    assert len(asked) == 1 and len(centred) == 1
    r.close()


@pytest.mark.ui
def test_right_click_on_a_preview_charts_value_axis_offers_no_tag(qapp):
    """A preview chart's value axis lies left of its time span: a right-click there
    offers no "Add tag at …" (over the plot it still does)."""
    win, _keys, _names, _r = _open(qapp, 5)
    try:
        assert win._charts and win._tag_menus           # the default previews
        tm = win._tag_menus[0]
        asked = []
        tm.menu = lambda t: asked.append(t)              # record; shows nothing
        p = tm.plot
        plot = p.getPlotItem().getViewBox().sceneBoundingRect()
        axis = p.getAxis("left")                         # (its bounding rect spans
        col = axis.parentItem().mapRectToScene(axis.geometry())   # the grid lines)
        axis_pt = QtCore.QPointF(col.center().x(), plot.center().y())
        assert axis_pt.x() < plot.left()                 # left of the time span
        right = QtCore.Qt.MouseButton.RightButton
        tm._click(_Click(axis_pt, right))
        assert asked == []
        tm._click(_Click(plot.center(), right))
        assert len(asked) == 1
    finally:
        win.close()


# -- the splitter ---------------------------------------------------------------

@pytest.mark.ui
def test_the_ribbon_cannot_be_dragged_to_nothing(qapp):
    win, _keys, _names, _r = _open(qapp, 10)
    try:
        w = win.ribbon
        while not isinstance(w.parentWidget(), QtWidgets.QSplitter):
            w = w.parentWidget()
        split = w.parentWidget()
        assert not split.childrenCollapsible()
        split.setSizes([10_000] + [0] * (split.count() - 1))   # drag it shut
        _pump(qapp, timeout=0.1)
        assert win.ribbon.height() >= 130
    finally:
        win.close()


# -- the search box ---------------------------------------------------------------

@pytest.mark.ui
def test_search_narrows_the_list_and_the_ribbon_and_counts(qapp):
    win, keys, names, _r = _open(qapp, 60)
    try:
        assert win._search.isClearButtonEnabled()
        hint = win._search.placeholderText()            # says what it searches …
        assert all(w in hint for w in ("name", "device", "ID"))
        box = win._search                               # … and is not cut off
        room = box.width() - 2 * 7 - 4
        assert box.fontMetrics().horizontalAdvance(hint) <= room
        assert win._search.toolTip() and win._count.toolTip()
        assert win._count.text() == "60 of 60 channels"
        width = win.ribbon._gutter.width()
        _search(qapp, win, "tpg")                       # a device name, any case
        tpg = [k for k in keys if k.startswith("tpg256a-1/")]
        assert len(tpg) == 12
        assert win.ribbon._rows == tpg and _list_shown(win) == tpg
        assert win._count.text() == "12 of 60 channels"
        assert win.ribbon._gutter.width() == width       # the time axis doesn't jump
        _search(qapp, win, "TPG")
        assert win.ribbon._rows == tpg
        _search(qapp, win, "lsa31-24281/ch2")           # a source id
        assert win.ribbon._rows == ["lsa31-24281/ch2"]
        _search(qapp, win, "motor   5")                 # every word, any spacing
        assert win.ribbon._rows == ["nxds-a/ch5"]
        assert win._count.text() == "1 of 60 channels"
        _search(qapp, win, "no such channel")
        assert win.ribbon._rows == [] and _list_shown(win) == []
        assert win._count.text() == "No match (0 of 60 channels)"
        _search(qapp, win, "")                          # an empty box shows all
        assert win.ribbon._rows == keys and _list_shown(win) == keys
        assert win._count.text() == "60 of 60 channels"
    finally:
        win.close()


@pytest.mark.ui
def test_a_new_search_starts_at_the_first_row_and_rows_keep_their_bars(qapp):
    win, keys, _names, resolver = _open(qapp, 60)
    try:
        r = win.ribbon
        r.vbar.setValue(r.vbar.maximum())
        calls = resolver.coverage_calls
        _search(qapp, win, "temperature")
        assert r.vbar.value() == 0
        _search(qapp, win, "")
        st = r._bar_state[keys[0]][1]
        assert st == tuple(win._cover[keys[0]])          # back with its bars …
        assert resolver.coverage_calls == calls           # … and no new read
    finally:
        win.close()


@pytest.mark.ui
def test_search_leaves_the_lens_and_the_checked_previews_alone(qapp):
    """The search is a view filter: the project's curated set (the lens), the
    "All" toggle and the checked preview charts are untouched, and the count's
    total is the lens's channels."""
    keys, _names, _cover = _channels(60)
    lens = set(keys[:40])
    before = set(lens)
    win, _keys, _names, _r = _open(qapp, 60, lens=lens)
    try:
        assert set(win._sources) == before
        checked = set(win._charts)
        assert checked                                   # the default three
        _search(qapp, win, "leak")
        assert lens == before and set(win._sources) == before
        assert not win._show_all and not win._all_chk.isChecked()
        assert set(win._charts) == checked               # previews stay
        lst = win._src_list
        still = {lst.item(i).data(QtCore.Qt.ItemDataRole.UserRole) for i in range(lst.count())
                 if lst.item(i).checkState() == QtCore.Qt.CheckState.Checked}
        assert still == checked                          # hidden rows keep their tick
        n = len([k for k in before if k.startswith("lsa31-24281/")])
        assert win._count.text() == f"{n} of 40 channels"
    finally:
        win.close()


@pytest.mark.ui
def test_search_does_not_change_the_projects_curation(qapp, make_window):
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        for key in ("mg/ch1", "mg/ch2", "psu/v"):
            w.dashboard._sources[key] = SourcePort(key, key.split("/")[-1],
                                                    "float", "", "dev", "device")
        project = w._project_mgr.active
        project.set_sources([{"key": "mg/ch1"}, {"key": "psu/v"}])
        curated = project.source_keys()
        w._open_timeline()
        qapp.processEvents()
        tl = w._timeline_win
        _search(qapp, tl, "psu")
        assert tl.ribbon._rows == ["psu/v"]
        assert w._project_mgr.active.source_keys() == curated
        assert w._curated_source_keys() == curated
        _search(qapp, tl, "")
        assert set(tl.ribbon._rows) == curated
    finally:
        w.close()


@pytest.mark.ui
def test_a_search_that_matches_nothing_says_so(qapp):
    """A search with no match leaves the list and the ribbon empty: the count and
    the ribbon say why (an empty ribbon must not read as "no data")."""
    win, keys, _names, _r = _open(qapp, 60)
    try:
        r = win.ribbon
        assert r.hint() == ""
        _search(qapp, win, "xyzzy")
        assert r._rows == [] and _list_shown(win) == []
        assert win._count.text() == "No match (0 of 60 channels)"
        assert "xyzzy" in r.hint() and "60" in r.hint()
        _search(qapp, win, "tpg")
        assert r.hint() == "" and win._count.text() == "12 of 60 channels"
        _search(qapp, win, "xyzzy")
        _search(qapp, win, "")
        assert r.hint() == "" and r._rows == keys
    finally:
        win.close()


@pytest.mark.ui
def test_default_ticks_land_on_channels_the_search_shows(qapp):
    """No saved tick applies (e.g. ticks saved in another project) and a search is
    already typed when the store's catalog lands: the default three ticks go to
    rows the list shows, never to channels hidden from the list and the ribbon,
    and to none when nothing matches."""
    win, keys, _names, _r = _open(qapp, 20)
    try:
        _untick_all(win)
        assert not win._charts
        win._saved_checks = {"other/x"}                  # another project's ticks
        _search(qapp, win, "motor")
        win._restore_checks()
        shown = _list_shown(win)
        assert len(shown) == 4
        assert _list_ticked(win) == shown[:3]            # used to tick hidden rows
        assert set(win._charts) == set(shown[:3])
        _untick_all(win)
        _search(qapp, win, "no such channel")
        win._restore_checks()
        assert _list_ticked(win) == [] and not win._charts
    finally:
        win.close()


@pytest.mark.ui
def test_the_search_starts_empty_each_time(qapp):
    """The search is not kept between openings: a leftover search would quietly
    hide channels in another project, or from the next person at a shared lab
    PC. A "search" an earlier build saved is ignored and not written again."""
    from ferrodac.ui._common import app_settings
    app_settings().setValue("timeline/state", json.dumps(
        {"checked": [], "speed": 30.0, "search": "lsa"}))
    win, keys, _names, _r = _open(qapp, 20)
    assert win._search.text() == "" and win.ribbon._rows == keys
    _search(qapp, win, "lsa")
    win.close()
    saved = json.loads(app_settings().value("timeline/state", ""))
    assert "search" not in saved and "checked" in saved
    win, keys, _names, _r = _open(qapp, 20)
    try:
        assert win._search.text() == ""
        assert win.ribbon._rows == keys and _list_shown(win) == keys
        assert win._count.text() == "20 of 20 channels"
    finally:
        win.close()


@pytest.mark.ui
def test_names_that_arrive_late_are_searched_and_shown(qapp):
    """A device's name can land after the window opened (on a later catalog sync,
    same channels): the list, the ribbon's names, the search and the preview
    chart's axis follow it."""
    from ferrodac.ui.timeline import TimelineWindow
    keys, names, cover = _channels(10)
    live: dict = {}
    win = TimelineWindow(_Resolver(cover), _Store(keys), TimeContext(),
                         names={}, sources_fn=lambda: dict(live))
    win.resize(1100, 720)
    win.show()
    _pump(qapp, timeout=0.2)
    try:
        _search(qapp, win, "pump stand")
        assert win.ribbon._rows == []
        late = {k: names[k].split(" · ")[0] + " · Pump stand" for k in keys[:2]}
        live.update(late)                                # the names land late
        win._sync_sources()
        assert win.ribbon._rows == keys[:2] and _list_shown(win) == keys[:2]
        assert win._count.text() == "2 of 10 channels"
        assert win._src_list.item(0).text() == late[keys[0]]
        assert [t for t, *_ in win.ribbon._labels] == [late[k] for k in keys[:2]]
        assert win._charts[keys[0]].getAxis("left").labelText == late[keys[0]]
    finally:
        win.close()
