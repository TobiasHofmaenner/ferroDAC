"""The campaign span in the app (DESIGN §8.3).

A project owns the time span of its measurements. Switching to a FINISHED campaign
parks the shared clock on that span and frames the charts; an OPEN one (still
measuring) leaves the clock live. The title and the workspace navigator rows say when
the project happened, and the control surface edits the span (``project.set_span``).
"""

import tempfile

import pytest

from ferrodac.core.control import ControlError

T0, T1 = 1_700_000_000.0, 1_700_003_600.0


def _row_text(nav, pid) -> str:
    root = nav._tree.invisibleRootItem()
    for i in range(root.childCount()):
        it = root.child(i)
        if (it.data(0, 0x0100) or {}).get("id") == pid:          # Qt.UserRole
            return it.text(0)
    raise AssertionError(f"no navigator row for {pid}")


def test_switch_to_finished_campaign_parks_the_clock(qapp, make_window):
    w = make_window()
    try:
        tc = w.time_context
        assert tc is not None and tc.following
        p = w._project_mgr.track(tempfile.mkdtemp(), "Old campaign")
        assert p.set_span(T0, T1)
        w._switch_project(p.id)
        assert tc.following is False
        a, b = tc.window
        assert abs(a - T0) < 1e-6 and abs(b - T1) < 1e-6
        assert p.span_text and p.span_text in w.windowTitle()
        assert "Old campaign" in w.windowTitle()
        assert p.span_text in _row_text(w.navigator, p.id)
    finally:
        w.close()


def test_switch_to_open_campaign_keeps_the_clock_live(qapp, make_window):
    w = make_window()
    try:
        tc = w.time_context
        p = w._project_mgr.track(tempfile.mkdtemp(), "Running")      # opens now
        assert p.span[0] is not None and p.span[1] is None
        w._switch_project(p.id)
        assert tc.following is True
        assert "since" in w.windowTitle()
        assert "since" in _row_text(w.navigator, p.id)
    finally:
        w.close()


def test_switching_back_to_an_open_campaign_returns_the_clock_live(qapp, make_window):
    """A finished project parks the clock; switching back to an open one must not
    leave it on that other project's span (Run at… / ▶ Run at head default to the
    head) — unless the user navigated since the landing."""
    w = make_window()
    try:
        tc = w.time_context
        first = w._project_mgr.active.id
        width = tc.width
        done = w._project_mgr.track(tempfile.mkdtemp(), "Done")
        assert done.set_span(T0, T1)
        done2 = w._project_mgr.track(tempfile.mkdtemp(), "Done too")
        assert done2.set_span(T0 + 10, T1 + 10)
        w._switch_project(done.id)
        w._switch_project(done2.id)                # landing on landing
        assert tc.following is False
        w._switch_project(first)
        assert tc.following is True and tc.width == pytest.approx(width)
        assert tc.head > T1 + 1e6                  # live again, not the old span
        # a park the user made after the landing is theirs: left alone
        w._switch_project(done.id)
        tc.park(T0 + 100)
        w._switch_project(first)
        assert tc.following is False and tc.head == pytest.approx(T0 + 100)
    finally:
        w.close()


def test_startup_lands_on_a_finished_campaign(qapp, make_window, tmp_path):
    """A finished campaign as the last-active project: the next launch opens parked
    on its data, not on the live tail."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    p = w._project_mgr.track(tempfile.mkdtemp(), "Done")
    assert p.set_span(T0, T1)
    w._switch_project(p.id)
    w.close()
    w2 = make_window(app_dir=app_dir)
    try:
        assert w2._project_mgr.active.id == p.id
        assert w2.time_context.following is False
        a, b = w2.time_context.window
        assert abs(a - T0) < 1e-6 and abs(b - T1) < 1e-6
    finally:
        w2.close()


def test_control_surface_edits_the_span(control_surface):
    w, s = control_surface
    active = s.dispatch("project.active")
    assert active["span_t1"] is None and active["span_t0"]          # opened at creation
    assert active["span"].startswith("since ")
    out = s.dispatch("project.set_span", {"t0": T0, "t1": T1})
    assert (out["span_t0"], out["span_t1"]) == (T0, T1) and out["span"]
    assert w._project_mgr.active.span == (T0, T1)
    assert out["span"] in w.windowTitle()
    out = s.dispatch("project.set_span", {"t0": T0, "t1": None})     # reopen
    assert out["span_t1"] is None
    with pytest.raises(ControlError):
        s.dispatch("project.set_span", {"t1": T1})                  # t0 is required
    with pytest.raises(ControlError):
        s.dispatch("project.set_span", {"t0": "soon"})
    assert w._project_mgr.active.span == (T0, None)                 # refused → unchanged
