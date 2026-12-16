"""The campaign span in the app (DESIGN §8.3).

A project owns the time span of its measurements. Switching to a FINISHED campaign
parks the shared clock on that span and frames the charts; an OPEN one (still
measuring) leaves the clock live. The title and the workspace navigator rows say when
the project happened, and the control surface edits the span (``project.set_span``).
"""

import json
import os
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


@pytest.mark.ui
def test_the_restored_charts_of_a_startup_landing_are_framed(qapp, make_window, tmp_path):
    """Merge-gate (integration): the startup landing framed the chart __init__ built,
    but the deferred session restore replaced it, and the restored chart autoranged
    with padding — the line short of both edges, as after an in-session switch it
    is not (Dashboard.zoom_to frames exactly, DESIGN §22 I-15)."""
    import time

    from qtpy.QtWidgets import QApplication
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    p = w._project_mgr.track(tempfile.mkdtemp(), "Done")
    assert p.set_span(T0, T1)
    w._switch_project(p.id)
    w.close()
    w2 = make_window(app_dir=app_dir)
    try:
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            QApplication.processEvents()          # the deferred session restore
            time.sleep(0.01)
        charts = [q for q in w2.dashboard.panels() if q.kind == "chart"]
        assert charts and not w2.time_context.following
        for c in charts:
            (a, b), _ = c.plot.getViewBox().viewRange()
            assert (a, b) == pytest.approx((T0, T1), abs=1e-6)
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


@pytest.mark.parametrize("payload", [{"t0": "inf"}, {"t0": 1e20},
                                     {"t0": 1_733_000_000_000},     # milliseconds
                                     {"t0": T0, "t1": 1e20}, {"t0": T0, "t1": "nan"}])
def test_set_span_verb_refuses_a_value_that_is_not_a_time(control_surface, payload):
    """Refused BEFORE anything is saved, so a bad value never reaches project.json
    (where it used to break every title refresh and the next launch)."""
    w, s = control_surface
    p = w._project_mgr.active
    s.dispatch("project.set_span", {"t0": T0, "t1": T1})
    with pytest.raises(ControlError, match="not a time"):
        s.dispatch("project.set_span", payload)
    assert p.span == (T0, T1)
    with open(os.path.join(p.path, "project.json"), encoding="utf-8") as fh:
        assert json.load(fh)["span"] == {"t0": T0, "t1": T1}
    w._update_project_title()                                      # still renders
    assert p.span_text in w.windowTitle()


def test_campaign_dialog_offers_only_times_set_span_accepts(qapp):
    from ferrodac.core.projects import SPAN_MAX, SPAN_MIN
    from ferrodac.ui.campaign import CampaignDialog
    dlg = CampaignDialog("P", T0, T1)
    try:
        for e in (dlg._start, dlg._end):
            assert e.minimumDateTime().toSecsSinceEpoch() >= SPAN_MIN
            assert e.maximumDateTime().toSecsSinceEpoch() <= SPAN_MAX
        assert dlg.values() == (T0, T1)
    finally:
        dlg.deleteLater()


def _hub_project(w, pid="hubB", version=4):
    """A ☁ hub project B (not active) as the hub sync would materialise it."""
    rec = {"id": pid, "name": "B on the hub", "version": version,
           "span_t0": T0, "span_t1": 0.0}
    return w._project_mgr.apply_hub_record(rec)


def test_editing_a_non_active_hub_projects_span_publishes_that_project(
        control_surface, monkeypatch):
    """The edit goes up as B's own record (version bumped), so the next hub
    snapshot does not revert it; the unrelated active project is not bumped."""
    w, s = control_surface
    b = _hub_project(w)
    active = w._project_mgr.active
    assert active.id != b.id
    v_active = active.version
    sent = []
    monkeypatch.setattr(w.hub, "publish_project", sent.append)
    s.dispatch("project.set_span", {"id": b.id, "t0": T0, "t1": T1})
    assert [r["id"] for r in sent] == [b.id]
    assert (sent[0]["span_t0"], sent[0]["span_t1"]) == (T0, T1)
    assert sent[0]["version"] == 5 and active.version == v_active
    # the hub echoes B at that version: the edit survives
    w._project_mgr.apply_hub_record(dict(sent[0]))
    assert w._project_mgr.get(b.id).span == (T0, T1)


def test_campaign_dialog_and_rename_publish_a_non_active_hub_project(
        qapp, make_window, monkeypatch):
    from ferrodac.ui import app as app_mod
    from ferrodac.ui import campaign
    w = make_window()
    b = _hub_project(w)
    sent = []
    monkeypatch.setattr(w.hub, "publish_project", sent.append)

    class _Dlg:
        def __init__(self, *a, **kw):
            pass

        def exec(self):
            return True

        def values(self):
            return (T0, T1)
    monkeypatch.setattr(campaign, "CampaignDialog", _Dlg)
    w._navigator_edit("edit_span", {"id": b.id})
    assert [r["id"] for r in sent] == [b.id] and sent[0]["span_t1"] == T1
    monkeypatch.setattr(app_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **kw: ("B renamed", True)))
    w._navigator_edit("rename_project", {"id": b.id})
    assert [r["id"] for r in sent] == [b.id, b.id] and sent[1]["name"] == "B renamed"
    assert sent[1]["version"] > sent[0]["version"]
