"""The Timeline window reopens with its size, place and split (DESIGN §8.5.2, PR 14d).

Up to 1.4.2 the window was rebuilt at 1100 × 720 with a fixed split on every open
(it is WA_DeleteOnClose), and only the ticked channels and the speed were kept
("timeline/state"). Now this computer also keeps:
  * the window's size and place (and maximised) in "timeline/geometry", saved at
    every close, the app's quit included;
  * the split between the charts, the video preview and the ribbon in
    "timeline/split", as each shown pane's share, per set of panes shown, saved
    after a drag of a divider (and at close when the drag has not settled yet).
Both are per machine ("Mine") and kept apart from "timeline/state", which 1.4.2
and older rewrite whole at every close, so a downgrade and an upgrade keep them.

The fidelity probe `test_timeline_reopens_with_its_size_and_split` (branch
fix/layout-fidelity) is the first test here. Its `vsplit.setSizes()` became a real
mouse drag of the divider through the window system: the split is remembered
from the user's drag, not from a split the program sets (the default one follows
the number of channels).

Every test starts with nothing saved for the Timeline window: the root conftest's
autouse `_first_open_timeline_window` removes the two keys from the test settings
store before each test, so a Timeline another test left behind never sizes this
one.
"""

import json
import math
import os
import subprocess
import sys
import time

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui

#: the two per-machine keys (app_settings()); 1.4.2 and older never write them
GEOMETRY = "timeline/geometry"
SPLIT = "timeline/split"


def _pump(qapp, ms=60):
    end = time.time() + ms / 1000
    while time.time() < end:
        qapp.processEvents()
        time.sleep(0.002)
    qapp.processEvents()


def _open(qapp, w):
    w._open_timeline()
    tl = w._timeline_win
    if tl is None:
        pytest.skip("timeline unavailable (no durable store)")
    return tl


def _shown(tl) -> list:
    vs = tl._vsplit
    return [i for i in range(vs.count()) if not vs.widget(i).isHidden()]


def _drag_ribbon_divider(qapp, tl, dy: int) -> None:
    """Drag the divider above the ribbon by `dy` px with the mouse, through the
    window system (QTest on the QWindow), like a real press, moves and release."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QSplitterHandle
    handle = tl._vsplit.handle(_shown(tl)[-1])
    at = handle.mapTo(tl, handle.rect().center())
    assert isinstance(tl.childAt(at), QSplitterHandle)
    win = tl.windowHandle()
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    for i in range(1, 7):
        QTest.mouseMove(win, QPoint(at.x(), at.y() + dy * i // 6))
        _pump(qapp, 20)
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(at.x(), at.y() + dy))
    _pump(qapp, 30)


def _saved(key):
    from ferrodac.ui._common import app_settings
    return app_settings().value(key, None)


#: set by the subprocess test below, which gives Qt a screen the window fits on
_BIG_SCREEN_ENV = "FERRODAC_TEST_TIMELINE_BIG_SCREEN"


def _as_left(tl) -> dict:
    return {"size": tl.size().toTuple(), "pos": tl.pos().toTuple(),
            "split": tl._vsplit.sizes()}


def _assert_as_left(tl, left: dict) -> None:
    """The window as it was left: its split always, its size and place where the
    screen holds them. Qt fits a restored window that does not fit on the screen
    into it (as on a smaller monitor than the one it was closed on): this test
    process's offscreen screen is 800 × 800, narrower than the Timeline, so here
    only the height and the split come back exactly; the subprocess test runs the
    reopen test again on a 1920 × 1080 screen, where all of it does."""
    from qtpy.QtCore import QPoint, QRect, QSize
    fits = tl.screen().availableGeometry().contains(
        QRect(QPoint(*left["pos"]), QSize(*left["size"])))
    if os.environ.get(_BIG_SCREEN_ENV):
        assert fits                              # the strict branch runs there
    assert tl._vsplit.sizes() == left["split"]
    if fits:
        assert tl.size().toTuple() == left["size"]
        assert tl.pos().toTuple() == left["pos"]
    else:                                        # (Qt also moves it into view)
        assert tl.height() == left["size"][1]


def test_timeline_reopens_with_its_size_and_split(qapp, make_window, tmp_path):
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    default = (tl.size().toTuple(), tl._vsplit.sizes())
    # wider than the window's minimum with any font: the minimum grows with the
    # font (GitHub's runners draw with DejaVu Sans: about 1060 px once the reopened
    # window is filled, so a 1040 px window came back wider)
    tl.resize(1240, 600)
    tl.move(40, 30)
    _pump(qapp, 50)
    _drag_ribbon_divider(qapp, tl, -90)          # the ribbon 90 px taller
    left = _as_left(tl)
    assert left["size"] != default[0] and left["split"] != default[1]
    tl.close()                                   # before the drag's save settled
    _pump(qapp, 100)

    tl2 = _open(qapp, w)
    _assert_as_left(tl2, left)                   # at the first frame: applied in
    _pump(qapp, 100)                             # the first show, before any paint
    _assert_as_left(tl2, left)
    tl2.close()


def test_with_a_screen_that_holds_it_the_size_and_place_come_back_exactly(tmp_path):
    """The reopen test again, in a process whose offscreen screen is 1920 × 1080."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = tmp_path / "screen.json"
    cfg.write_text(json.dumps({"screens": [{
        "name": "OffscreenScreen", "x": 0, "y": 0, "width": 1920, "height": 1080,
        "logicalDpi": 96, "logicalBaseDpi": 96, "dpr": 1}]}), encoding="utf-8")
    env = {**os.environ, "QT_QPA_PLATFORM": f"offscreen:configfile={cfg}",
           _BIG_SCREEN_ENV: "1"}
    test = "tests/test_timeline_window_memory.py::test_timeline_reopens_with_its_size_and_split"
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-m", "ui or not ui", f"--basetemp={tmp_path / 'bt'}", test],
                       capture_output=True, text=True, cwd=root, env=env, timeout=300)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout[-3000:] + r.stderr[-3000:]


def test_the_split_is_kept_in_proportion_at_another_window_size(qapp, make_window,
                                                               tmp_path):
    from ferrodac.ui._common import app_settings
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    tl.resize(1100, 520)
    _pump(qapp, 100)
    _drag_ribbon_divider(qapp, tl, -120)
    shown = _shown(tl)
    sizes = tl._vsplit.sizes()
    share = sizes[shown[-1]] / sum(sizes[i] for i in shown)
    tl.close()
    _pump(qapp, 100)
    app_settings().remove(GEOMETRY)          # the next open at the default size

    tl2 = _open(qapp, w)
    _pump(qapp, 100)
    assert tl2.size().toTuple() == (1100, 720)
    sizes2 = tl2._vsplit.sizes()
    total2 = sum(sizes2[i] for i in shown)
    assert total2 > sum(sizes[i] for i in shown)  # a taller split …
    assert abs(sizes2[shown[-1]] - share * total2) <= 1   # … the ribbon's same share
    tl2.close()


def test_a_drag_is_saved_once_it_settles(qapp, make_window, tmp_path):
    """Saved without a close, so a crash right after keeps it."""
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    _drag_ribbon_divider(qapp, tl, -60)
    _pump(qapp, 600)
    saved = json.loads(_saved(SPLIT))
    shown = _shown(tl)
    sizes = tl._vsplit.sizes()
    names = "+".join(tl._pane_names[i] for i in shown)
    assert list(saved) == [names]
    want = [sizes[i] / sum(sizes[j] for j in shown) for i in shown]
    assert saved[names] == pytest.approx(want, abs=1e-6)
    tl.close()


def test_the_first_open_is_as_before_and_an_undragged_split_is_not_kept(
        qapp, make_window, tmp_path):
    """Nothing saved (the first open after the upgrade): the 1.4.2 window, 1100 × 720
    with the ribbon tall enough for its rows. A close without a drag keeps the size
    but not the split, so the ribbon still fits the next project's channels. The
    1.4.2 key keeps exactly its two values."""
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    assert tl.size().toTuple() == (1100, 720)
    sizes, shown, default = tl._vsplit.sizes(), _shown(tl), tl._split_default
    total = sum(sizes[i] for i in shown)          # Qt scales the default to fit
    want = default[shown[-1]] / sum(default[i] for i in shown) * total
    assert abs(sizes[shown[-1]] - want) <= 1
    tl.close()
    _pump(qapp, 100)
    assert _saved(GEOMETRY)
    assert _saved(SPLIT) is None
    assert set(json.loads(_saved("timeline/state"))) == {"checked", "speed"}


def test_unreadable_saved_values_open_the_default_window(qapp, make_window, tmp_path):
    from ferrodac.ui._common import app_settings
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    default = (tl.size().toTuple(), tl._vsplit.sizes())
    tl.close()
    _pump(qapp, 100)
    for geometry, split in (("bm90IGEgZ2VvbWV0cnk=", "{not json"),
                            ("ä ö", json.dumps(["a list"])),
                            ("", json.dumps({"charts+ribbon": [0.5, "x"]})),
                            ("", json.dumps({"charts+ribbon": [0.5, -0.5]})),
                            ("", json.dumps({"charts+ribbon": [1.0]}))):
        s = app_settings()
        s.setValue(GEOMETRY, geometry)
        s.setValue(SPLIT, split)
        tl = _open(qapp, w)
        _pump(qapp, 60)
        assert (tl.size().toTuple(), tl._vsplit.sizes()) == default, (geometry, split)
        tl.close()
        _pump(qapp, 60)


def test_byte_strings_in_the_settings_open_the_window(qapp, make_window, tmp_path):
    """A byte string where text is expected (bytes that are not UTF-8 make a type=str
    read raise) opens the default window; the raw saveGeometry() bytes, which a
    later version may store in place of base64, give the size and place back."""
    from qtpy.QtCore import QByteArray
    from ferrodac.ui._common import app_settings
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    default = (tl.size().toTuple(), tl._vsplit.sizes())
    tl.close()
    _pump(qapp, 100)
    bad = QByteArray(b"\xff\xfe\xd9")
    for geometry, split in ((bad, bad), (bad, None), (None, bad),
                            (QByteArray(b"not a geometry"), b"\x80{}")):
        s = app_settings()
        for key, value in ((GEOMETRY, geometry), (SPLIT, split)):
            if value is None:
                s.remove(key)
            else:
                s.setValue(key, value)
        s.sync()
        tl = _open(qapp, w)
        _pump(qapp, 60)
        assert (tl.size().toTuple(), tl._vsplit.sizes()) == default, (geometry, split)
        tl.close()
        _pump(qapp, 60)

    tl = _open(qapp, w)
    tl.resize(1000, 500)
    _pump(qapp, 100)
    blob = tl.saveGeometry()                     # the raw bytes, not base64
    tl.close()
    _pump(qapp, 100)
    app_settings().setValue(GEOMETRY, QByteArray(blob))
    tl = _open(qapp, w)
    _pump(qapp, 60)
    assert tl.size().toTuple()[1] == 500         # (the 800 px wide screen fits the width)
    tl.close()


def test_a_window_closed_maximised_reopens_maximised_with_its_split(
        qapp, make_window, tmp_path):
    """Maximised, the window gets its full size only after it is shown, so the split
    laid at the first show (at the window's normal size, where the panes' minimum
    heights bend it) is laid again over the maximised height."""
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    tl.resize(1000, 420)                         # a small normal size …
    _pump(qapp, 100)
    tl.showMaximized()                           # … then maximised
    _pump(qapp, 150)
    assert tl.isMaximized()
    shown = _shown(tl)
    sizes = tl._vsplit.sizes()
    # the charts down to their minimum: at the normal size the ribbon could not
    # keep this share and the charts no less than 80 px
    _drag_ribbon_divider(qapp, tl, -(sizes[shown[0]] - 80))
    left = tl._vsplit.sizes()
    assert left[shown[0]] == 80
    tl.close()
    _pump(qapp, 100)

    tl2 = _open(qapp, w)
    _pump(qapp, 200)
    assert tl2.isMaximized()
    assert tl2._vsplit.sizes() == left
    tl2.close()


def _add_camera(w) -> None:
    """A camera with one recorded segment in the window's video store."""
    root = w._video_store.root
    d = os.path.join(root, "camA")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "seg_1.mp4"), "wb") as f:
        f.write(b"x")
    now = time.time()
    with open(os.path.join(d, "index.json"), "w", encoding="utf-8") as f:
        json.dump([{"t0": now - 600, "t1": now - 10, "file": "seg_1.mp4", "size": 1,
                    "synced": False}], f)


def test_the_video_preview_coming_brings_its_split(qapp, make_window, tmp_path):
    """A camera's video appears while the Timeline is open: the split saved for
    charts, video and ribbon is laid out; when it goes, the one saved without it."""
    from ferrodac.ui._common import app_settings
    app_settings().setValue(SPLIT, json.dumps({"charts+video+ribbon": [0.3, 0.3, 0.4],
                                               "charts+ribbon": [0.75, 0.25]}))
    w = make_window(app_dir=tmp_path / "app")
    if getattr(w, "_video_store", None) is None:
        pytest.skip("no video store")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    if [tl._pane_names[i] for i in _shown(tl)] != ["charts", "ribbon"]:
        pytest.skip("a camera has video here")

    def shares():
        shown = _shown(tl)
        sizes = tl._vsplit.sizes()
        return [sizes[i] / sum(sizes[j] for j in shown) for i in shown]

    assert shares() == pytest.approx([0.75, 0.25], abs=0.005)
    _add_camera(w)
    tl._refresh_video_coverage()                 # what the live tick does every 2 s
    end = time.time() + 5
    while "camA" not in tl._video_cover and time.time() < end:
        _pump(qapp, 20)
    tl._sync_video_cameras()
    _pump(qapp, 60)
    assert [tl._pane_names[i] for i in _shown(tl)] == ["charts", "video", "ribbon"]
    assert shares() == pytest.approx([0.3, 0.3, 0.4], abs=0.005)
    tl._video_cover = {}                         # … and the camera's video goes
    tl._sync_video_cameras()
    _pump(qapp, 60)
    assert [tl._pane_names[i] for i in _shown(tl)] == ["charts", "ribbon"]
    assert shares() == pytest.approx([0.75, 0.25], abs=0.005)
    tl.close()


def test_each_set_of_panes_keeps_its_own_split(qapp, make_window, tmp_path):
    """The video preview shows only while a camera has video: a split dragged
    without it leaves the one saved with it alone, and is not applied to it."""
    from ferrodac.ui._common import app_settings
    from ferrodac.ui.timeline import GEOMETRY_KEY, SPLIT_KEY, load_split_shares
    assert (GEOMETRY_KEY, SPLIT_KEY) == (GEOMETRY, SPLIT)
    with_video = {"charts+video+ribbon": [0.5, 0.2, 0.3]}
    app_settings().setValue(SPLIT, json.dumps(with_video))
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    _pump(qapp, 100)
    names = [tl._pane_names[i] for i in _shown(tl)]
    if "video" in names:
        pytest.skip("a camera has video here")
    assert load_split_shares(names) is None      # nothing for these panes yet
    _drag_ribbon_divider(qapp, tl, -40)
    tl.close()
    _pump(qapp, 100)
    saved = json.loads(_saved(SPLIT))
    assert saved["charts+video+ribbon"] == with_video["charts+video+ribbon"]
    assert set(saved) == {"charts+video+ribbon", "+".join(names)}
    assert load_split_shares(["charts", "video", "ribbon"]) == pytest.approx(
        [0.5, 0.2, 0.3])


def test_quitting_the_app_with_the_timeline_open_keeps_its_size(qapp, make_window,
                                                                tmp_path):
    """Closing the main window quits the app; the Timeline still open is closed by
    that quit and saves its size and its unsettled drag on the way out."""
    from qtpy.QtCore import QTimer
    w = make_window(app_dir=tmp_path / "app")
    w.show()
    tl = _open(qapp, w)
    tl.resize(1050, 600)
    _pump(qapp, 100)
    _drag_ribbon_divider(qapp, tl, -50)
    left = _as_left(tl)
    close = QTimer(singleShot=True, interval=0)
    close.timeout.connect(w.close)               # → QApplication.quit()
    guard = QTimer(singleShot=True, interval=20_000)
    # never hang the suite: exit() can't be refused, as a refused quit() could be
    guard.timeout.connect(lambda: qapp.exit(1))
    close.start()
    guard.start()
    rc = qapp.exec()
    guard.stop()
    assert rc == 0, "the main window's close did not quit the app"
    assert _saved(GEOMETRY) and _saved(SPLIT)

    w2 = make_window(app_dir=tmp_path / "app")
    tl2 = _open(qapp, w2)
    _pump(qapp, 100)
    _assert_as_left(tl2, left)
    tl2.close()


@pytest.mark.parametrize("px", [[469, 167], [256, 220], [1, 999, 2], [333, 0, 334],
                                [1234, 1, 1, 2]])
def test_whole_pixels_round_trip_through_shares(px):
    from ferrodac.ui.timeline import _SPLIT_DIGITS, _apportion
    total = sum(px)
    shares = [round(p / total, _SPLIT_DIGITS) for p in px]
    norm = [s / sum(shares) for s in shares]
    assert _apportion(norm, total) == px
    assert sum(_apportion(norm, total + 37)) == total + 37
    assert all(math.isfinite(s) for s in norm)


def test_a_timeline_left_by_another_test_is_forgotten_1_of_2(qapp, make_window,
                                                            tmp_path):
    """Leaves a resized Timeline and a dragged split saved: the next test must not
    see them (the conftest clears both keys before every test)."""
    w = make_window(app_dir=tmp_path / "app")
    tl = _open(qapp, w)
    tl.resize(900, 450)
    _pump(qapp, 100)
    _drag_ribbon_divider(qapp, tl, -40)
    tl.close()
    _pump(qapp, 100)
    assert _saved(GEOMETRY) and _saved(SPLIT)


def test_a_timeline_left_by_another_test_is_forgotten_2_of_2(qapp):
    assert _saved(GEOMETRY) is None and _saved(SPLIT) is None
