"""Head jumps translate the window instead of collapsing it (UC-5).

In GROW mode the window is (min(anchor, head), head). A navigation that moved
only the head (step back/forward, seek, Fit, date jump) left the anchor where it
was, so jumping into the past collapsed the window onto the head:
(400, 1000) -> (400, 700) -> (400, 400). `TimeContext.shift_to` translates the
window, keeping its width, and the explicit-window navigations set both edges.
"""

import types

import pytest

from ferrodac.store.replay import TimeContext

NOW = 1000.0


def _grow_tc():
    """A Qt-free TimeContext at a fixed now, in grow mode with window (400, 1000)."""
    tc = TimeContext(width=600, now_fn=lambda: NOW)
    tc.set_grow(True)                                  # anchor = head - width = 400
    assert tc.window == (400.0, 1000.0)
    return tc


# -- TimeContext.shift_to (Qt-free) -------------------------------------------
def test_shift_to_keeps_width_in_grow_mode():
    tc = _grow_tc()
    nav0 = tc.nav
    tc.shift_to(700)
    assert tc.window == (100.0, 700.0)
    assert tc.following is False and tc.playing is False
    assert tc.nav == nav0 + 1                          # navigation: the slice re-streams
    tc.shift_to(tc.head - 300)
    assert tc.window == (-200.0, 400.0)


def test_shift_to_clamps_front_to_now():
    tc = _grow_tc()
    tc.shift_to(400)
    assert tc.window == (-200.0, 400.0)
    tc.shift_to(1300)                                  # past now: front clamps, width kept
    assert tc.head == NOW
    assert tc.window == (400.0, 1000.0)


@pytest.mark.parametrize("target", [700.0, 1300.0])
def test_shift_to_equals_park_in_slide_mode(target):
    a = TimeContext(width=600, now_fn=lambda: NOW)
    b = TimeContext(width=600, now_fn=lambda: NOW)
    a.park(target)
    b.shift_to(target)
    for attr in ("head", "width", "window", "following", "playing", "nav",
                 "grow", "anchor"):
        assert getattr(b, attr) == getattr(a, attr), attr


def test_shift_to_recovers_collapsed_window():
    tc = TimeContext(width=600, now_fn=lambda: NOW)
    tc.grow, tc.anchor = True, tc.head                 # anchored at launch == now
    assert tc.window == (NOW, NOW)                     # collapsed to a line
    tc.shift_to(700)                                   # falls back to tc.width
    assert tc.window == (100.0, 700.0)


# -- the UI navigations that used to move only the head -----------------------
@pytest.mark.ui
def test_player_step_back_twice_keeps_width(qapp):
    from ferrodac.ui.player import PlayerBar
    tc = _grow_tc()
    bar = PlayerBar(tc)
    try:
        bar._back()
        t0, t1 = tc.window
        assert t1 - t0 == 600.0 and t1 == 700.0
        bar._back()
        t0, t1 = tc.window
        assert t1 - t0 == 600.0 and t1 == 400.0
        bar._fwd()
        assert tc.window == (100.0, 700.0)
    finally:
        bar.close()
        bar.deleteLater()


@pytest.mark.ui
def test_timeline_fit_and_date_jump_set_explicit_window(monkeypatch):
    from ferrodac.ui import timeline
    tc = _grow_tc()

    # Fit: the window becomes exactly what the ribbon shows
    vb = types.SimpleNamespace(viewRange=lambda: [[100.0, 300.0], [0.0, 1.0]])
    ribbon = types.SimpleNamespace(
        getPlotItem=lambda: types.SimpleNamespace(getViewBox=lambda: vb))
    timeline.TimelineWindow._fit_to_view(types.SimpleNamespace(tc=tc, ribbon=ribbon))
    assert tc.window == (100.0, 300.0)

    # Date jump: the window becomes the picked range
    class FakeDateJump:
        def __init__(self, *a, **kw):
            pass

        def exec(self):
            return True

        def epoch_range(self):
            return (500.0, 800.0)

    monkeypatch.setattr(timeline, "DateJumpDialog", FakeDateJump)
    fake = types.SimpleNamespace(
        tc=tc, _sources=[], _day_densities=lambda: {},
        resolver=types.SimpleNamespace(coverage=lambda k: []))
    timeline.TimelineWindow._open_calendar(fake)
    assert tc.window == (500.0, 800.0)
    assert tc.following is False and tc.playing is False


@pytest.mark.ui
def test_timeline_recenter_uses_current_window_width():
    """Double-click recenter sizes from the current WINDOW (the grow span), not the
    stale slide width; a collapsed window falls back to tc.width."""
    from ferrodac.ui import timeline
    tc = TimeContext(width=100, now_fn=lambda: NOW)
    tc.grow, tc.anchor = True, 400.0                   # grow window (400, 1000): 600 wide
    timeline.TimelineWindow._recenter(types.SimpleNamespace(tc=tc), 200.0)
    assert tc.window == (-100.0, 500.0)

    tc.anchor = tc.head                                # collapsed onto the head
    timeline.TimelineWindow._recenter(types.SimpleNamespace(tc=tc), 200.0)
    assert tc.window == (150.0, 250.0)                 # tc.width (100) fallback
