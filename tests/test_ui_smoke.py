"""UI smoke tests (offscreen Qt).

Not pixel-level — these construct the real widgets and exercise the paths that
have actually broken in the past (window build, replay reset, the time-axis
waterfall, device-qualified labels). Fast, headless, and they fail loudly on an
import/wiring regression. Marked `ui` so the lightweight CI gate can skip Qt.
"""

import types

import numpy as np
import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")


def _wait_tasks(w, qapp, timeout=10.0):
    """Pump the event loop until the window's background TaskRunner is idle (git
    push/clone, exports, backups now run as tasks — §21.3) and its project-git queue
    has nothing running or waiting (commits run through it, off the GUI thread)."""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline and (w._tasks.active() or w._git_ops.busy()):
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()


def _alias_remote(monkeypatch, bare, alias="https://git.example.com/o/shared.git"):
    """A hub-supplied git remote must be a network URL (HY-2), so hand out `alias`
    and have every git this process starts fetch/push it from the local bare repo
    instead (url.<bare>.insteadOf, via git's GIT_CONFIG_* environment)."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{bare}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", alias)
    return alias


def _inert_hub_client():
    """Stands in for a hub stream client (makes the hub look connected); the
    window's close disconnects it through the two-phase stop."""
    return types.SimpleNamespace(request_stop=lambda: None,
                                 join_worker=lambda timeout=None: True)


def _process_until(qapp, cond, timeout=3.0):
    """Pump the event loop until cond() is true (or timeout). The reliable way to await a
    deferred ``QTimer.singleShot(0, …)`` — a SINGLE processEvents() can miss a 0-ms timer whose
    firing depends on prior events in the queue."""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


@pytest.mark.ui
def test_mainwindow_constructs(qapp, make_window):
    w = make_window()
    try:
        assert w.time_context.grow is True          # default: grow from launch
        assert w.replay.playback.store is w.resolver  # replay reads via the resolver
    finally:
        w.close()


@pytest.mark.ui
def test_ensure_ext_manager_without_injected_manager(qapp, make_window):
    """With no ExtensionManager injected (main() failed to build one), the Extensions
    menu builds its own under <AppConfigLocation>/extensions. Regression: this path
    raised NameError (QStandardPaths was never imported at module level in app.py).
    The repo conftest points XDG_CONFIG_HOME at a tempdir, so nothing real is touched."""
    import os
    from qtpy.QtCore import QStandardPaths
    from ferrodac.extensions import ExtensionManager
    w = make_window()                           # extensions=None (the default)
    try:
        assert w._extensions is None
        mgr = w._ensure_ext_manager()
        assert isinstance(mgr, ExtensionManager)
        cfg = QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)
        assert cfg
        assert mgr.root == os.path.join(cfg, "extensions")
        assert w._ensure_ext_manager() is mgr       # built once, then reused
    finally:
        w.close()


@pytest.mark.ui
def test_open_extensions_warns_instead_of_raising(qapp, monkeypatch, make_window):
    """A failure building the extension manager / dialog surfaces as a warning box,
    not an exception escaping the menu slot."""
    import ferrodac.ui.app as app_mod
    warned = []

    class _Box:
        @staticmethod
        def warning(parent, title, text):
            warned.append((title, text))

    def _boom():
        raise OSError("config dir unreadable")

    w = make_window()
    try:
        monkeypatch.setattr(app_mod, "QMessageBox", _Box)
        monkeypatch.setattr(w, "_ensure_ext_manager", _boom)
        w._open_extensions()                        # must not raise
        assert len(warned) == 1
        assert "config dir unreadable" in warned[0][1]
    finally:
        w.close()


@pytest.mark.ui
def test_control_api_port_helpers(qapp, monkeypatch, make_window):
    """The CONFIGURED bind-port (env/setting/default) and the RUNNING-port getter are
    DISTINCT methods (an earlier same-name collision made the getter return the config)."""
    from ferrodac.ui.app import MainWindow
    monkeypatch.setenv("FERRODAC_CONTROL_PORT", "9191")
    assert MainWindow._configured_control_port() == 9191        # env wins for the bind port
    monkeypatch.setenv("FERRODAC_CONTROL_PORT", "notaport")     # bad env → ignored, no crash
    assert isinstance(MainWindow._configured_control_port(), int)
    w = make_window()
    try:
        assert w._control_api_port() == 0            # not running → 0 (the getter, NOT the resolver)
    finally:
        w.close()


@pytest.mark.ui
def test_open_timeline_and_tick(qapp, make_window):
    w = make_window()
    try:
        w._open_timeline()
        qapp.processEvents()
        for _ in range(4):                          # every 4th tick (2 s) runs the
            w._timeline_win._live_tick()            # source-sync + coverage path
        qapp.processEvents()
    finally:
        w.close()


def _scan(t, x):
    from ferrodac.core.trace import Trace
    return types.SimpleNamespace(
        key="k", t=t, value=Trace(x=x, y=np.exp(-((x - 18) ** 2))), partial=False)


@pytest.mark.ui
def test_waterfall_time_axis_window(qapp):
    from qtpy.QtCore import QRectF
    from ferrodac.ui.panels import WaterfallPanel
    p = WaterfallPanel()
    p.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    p._src_key = "k"
    x = np.linspace(1, 50, 64)
    t0 = 1_000_000.0
    p.clear_history()
    p.set_window(t0, t0 + 3600)                     # Y range = the timeline window
    p.feed([_scan(t0 + i * 120, x) for i in range(30)])   # sparse → real gaps
    p._do_render()                                  # renders are throttled (~2 Hz) —
    #                                                 flush the pending one directly
    # the image is PLACED over the window in time (deterministic, no layout needed)
    rect: QRectF = p.img.mapRectToView(p.img.boundingRect())
    lo, hi = sorted((rect.top(), rect.bottom()))
    assert abs(lo - t0) < 1 and abs(hi - (t0 + 3600)) < 1, "waterfall Y not mapped to the window"


@pytest.mark.ui
def test_waterfall_hold_vs_discrete(qapp):
    from ferrodac.ui.panels import _time_binned
    y = np.ones(8, dtype=np.float32)
    scans = [(1000.0 + i * 10, y) for i in range(8)]    # regular 10 s cadence
    img_hold, _ = _time_binned(scans, 1000, 1100, 100, hold=True)
    img_disc, _ = _time_binned(scans, 1000, 1100, 100, hold=False)
    filled_hold = int(np.sum(np.any(np.isfinite(img_hold), axis=1)))
    filled_disc = int(np.sum(np.any(np.isfinite(img_disc), axis=1)))
    assert filled_hold > 60 and filled_disc == 8     # hold continuous, discrete = 1/scan
    # a real outage (>> local cadence) stays blank under hold
    scans2 = [(1000.0 + i * 10, y) for i in range(5)] + [(1700.0 + i * 10, y) for i in range(5)]
    img2, _ = _time_binned(scans2, 1000, 1800, 400, hold=True)
    assert np.all(np.isnan(img2[int((1350 - 1000) / 800 * 400)]))


@pytest.mark.ui
def test_projects_default_create_switch(qapp, make_window):
    import tempfile
    w = make_window()
    try:
        mgr = w._project_mgr
        assert mgr.active.name == "Default"               # built-in home
        assert "— Default" in w.windowTitle()             # (+ its campaign span, §8.3)
        # track a project in a chosen folder (what _add_project does post-dialog)
        p = mgr.track(tempfile.mkdtemp(), "Experiment 1")
        w.navigator.refresh()
        w._switch_project(p.id)
        assert mgr.active.name == "Experiment 1"
        assert len(w.navigator.project_ids()) == 2
        assert w.navigator.active_project_name == "Experiment 1"
        assert w._runs_dir().startswith(mgr.active.path)   # recordings file under it
        did = next(pp.id for pp in mgr.projects() if pp.name == "Default")
        w._switch_project(did)
        assert mgr.active.name == "Default"
    finally:
        w.close()


@pytest.mark.ui
def test_tag_project_lens(qapp):
    from ferrodac.core.markers import MarkerModel
    ms = MarkerModel()
    ms.default_projects = ["pA"]                      # new tags file under the active
    ms.add(1.0, label="in A")                         # → pA by default
    b = ms.add(2.0, label="in B", projects=["pB"])
    ms.add(3.0, label="unfiled", projects=[])
    assert {m.label for m in ms.visible()} == {"in A", "in B", "unfiled"}  # no lens
    ms.set_lens(["pA"])                               # active-project lens
    assert {m.label for m in ms.visible()} == {"in A", "unfiled"}   # B hidden, unfiled kept
    ms.set_lens(None)
    assert len(ms.visible()) == 3                     # widen → all
    ms.add_to_project(b, "pA")                        # re-file B into A
    ms.set_lens(["pA"])
    assert "in B" in {m.label for m in ms.visible()}
    assert len(ms.all()) == 3                         # the catalog is never filtered


@pytest.mark.ui
def test_project_sets_tag_lens(qapp, make_window):
    w = make_window()
    try:
        assert w.dashboard.markers.lens == {w._project_mgr.active.id}   # active lens
        w._set_tag_lens_all(True)
        assert w.dashboard.markers.lens is None                        # show all
        w._set_tag_lens_all(False)
        import tempfile
        p = w._project_mgr.track(tempfile.mkdtemp(), "Exp")
        w._switch_project(p.id)
        assert w.dashboard.markers.lens == {w._project_mgr.active.id}   # follows switch
    finally:
        w.close()


@pytest.mark.ui
def test_project_sets_source_lens(qapp, make_window):
    import tempfile
    w = make_window()
    try:
        # a fresh project with no curation = no lens (Sources shows everything)
        assert w.dashboard.source_lens is None
        # curate two channels on the active project → the lens narrows the view
        w._project_mgr.active.set_sources([{"key": "a/x"}, {"key": "b/y"}])
        w._apply_source_lens()
        assert w.dashboard.source_lens == {"a/x", "b/y"}
        # 'All' overrides the lens without forgetting the selection
        w._set_source_lens_all(True)
        assert w.dashboard.source_lens is None
        w._set_source_lens_all(False)
        assert w.dashboard.source_lens == {"a/x", "b/y"}
        # switching to an un-curated project clears the lens (not blank-by-default)
        p = w._project_mgr.track(tempfile.mkdtemp(), "Exp")
        w._switch_project(p.id)
        assert w.dashboard.source_lens is None
    finally:
        w.close()


@pytest.mark.ui
def test_channels_a_colleague_curates_while_the_dialog_is_open_stay(qapp, make_window,
                                                                    monkeypatch):
    from ferrodac.ui.app import _SourceCurateDialog
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    for key in ("a/x", "a/y", "a/z"):
        w.dashboard._sources[key] = SourcePort(key, key, "float", "V", "A", "device")
    p = w._project_mgr.active
    p.set_sources([{"key": "a/x"}, {"key": "a/y"}])

    def exec_(dlg):
        p.set_sources([{"key": k} for k in ("a/x", "a/y", "c/new")])    # by a sync
        dlg._checks["a/x"].setChecked(False)
        dlg._checks["a/z"].setChecked(True)
        return 1
    monkeypatch.setattr(_SourceCurateDialog, "exec", exec_)
    w._curate_sources()
    assert p.source_keys() == {"a/y", "a/z", "c/new"}


@pytest.mark.ui
def test_layout_add_and_autosave(qapp, make_window):
    import os
    import tempfile
    w = make_window()
    try:
        p = w._project_mgr.active
        # _on_add_layout writes a named file (no picker) + makes it the live one
        path = p.layout_path("Overview")
        w._write_session(path)
        w._active_layout_path = path
        assert "Overview" in p.layouts()
        # a named layout open → autosave writes IT too, not just working.json
        os.remove(path)
        w._do_autosave()
        assert os.path.exists(path) and os.path.exists(p.working_path)
        # opening another layout re-binds the live, autosaving target
        other = p.layout_path("Other")
        w._write_session(other)
        w._open_layout(other)
        assert w._active_layout_path == other
        # switching to a project with NO layouts creates a "Default" and lands in it
        q = w._project_mgr.track(tempfile.mkdtemp(), "Q")
        w._switch_project(q.id)
        assert "Default" in q.layouts()
        assert w._active_layout_path == q.layout_path("Default")
        # switching to a project that HAS layouts opens its FIRST one (alphabetical)
        r = w._project_mgr.track(tempfile.mkdtemp(), "R")
        open(r.layout_path("Alpha"), "w").write('{"layout": {"panels": []}}')
        open(r.layout_path("Zeta"), "w").write('{"layout": {"panels": []}}')
        w._switch_project(r.id)
        assert w._active_layout_path == r.layout_path("Alpha")
    finally:
        w.close()


def _layout_project_with_alpha(w, extra=()):
    """Track project R holding a 3-panel layout "Alpha" (plus 1-panel `extra`
    layouts), switch to it, then reset the live dashboard to ONE panel with no
    named layout open, autosaved to R's working.json. Returns R."""
    import tempfile
    r = w._project_mgr.track(tempfile.mkdtemp(), "R")
    w.dashboard.import_layout({})
    for _ in range(3):
        w.dashboard.add_panel("chart")
    w._write_session(r.layout_path("Alpha"))            # Alpha: 3 panels
    w.dashboard.import_layout({})
    w.dashboard.add_panel("chart")
    for name in extra:
        w._write_session(r.layout_path(name))           # the others: 1 panel
    w._switch_project(r.id)                             # no working.json yet → loads Alpha
    w._active_layout_path = None                        # …then the user leaves it
    w.dashboard.import_layout({})
    w.dashboard.add_panel("chart")                      # a 1-panel working dashboard
    w._do_autosave()
    assert r.layout_panels("Alpha") == 3
    return r


@pytest.mark.ui
def test_switch_back_does_not_clobber_named_layout(qapp, make_window):
    """Switching back to a project restores its working session; it must not bind
    the first named layout as the autosave target (the next autosave used to
    overwrite Alpha's 3 panels with the 1-panel working dashboard)."""
    w = make_window()
    try:
        home = w._project_mgr.active
        r = _layout_project_with_alpha(w)
        w._switch_project(home.id)
        w._switch_project(r.id)                         # back: working.json restores
        assert len(w.dashboard.panels()) == 1
        assert w._active_layout_path is None            # no layout was open in R
        w._do_autosave()
        assert r.layout_panels("Alpha") == 3            # untouched
    finally:
        w.close()


@pytest.mark.ui
def test_switch_back_relinks_layout_that_was_open(qapp, make_window):
    """A named layout that WAS open when the user switched away is re-bound on the
    way back (it keeps autosaving), even when it is not the first by name."""
    import json
    w = make_window()
    try:
        home = w._project_mgr.active
        r = _layout_project_with_alpha(w, extra=("Zeta",))
        w._open_layout(r.layout_path("Zeta"))
        w._do_autosave()
        with open(r.working_path, encoding="utf-8") as fh:
            assert json.load(fh)["active_layout"] == "Zeta"
        w._switch_project(home.id)
        assert w._active_layout_path is None            # home had none open
        w._switch_project(r.id)
        assert w._active_layout_path == r.layout_path("Zeta")
        w._do_autosave()
        assert r.layout_panels("Alpha") == 3            # the first layout untouched
    finally:
        w.close()


@pytest.mark.ui
def test_restart_relinks_open_layout(qapp, make_window):
    """A layout open at quit (working.json's 'active_layout') keeps autosaving after
    a restart: _restore_and_enable_autosave re-links it."""
    import json
    import os
    w = make_window()
    try:
        p = w._project_mgr.active
        alpha = p.layout_path("Alpha")
        layout = {"version": 1, "devices": [], "dock": {},
                  "layout": {"panels": [{"kind": "chart", "id": "chart-1"}]}}
        os.makedirs(os.path.dirname(alpha), exist_ok=True)
        with open(alpha, "w", encoding="utf-8") as fh:
            json.dump(layout, fh)
        with open(p.working_path, "w", encoding="utf-8") as fh:
            json.dump(dict(layout, active_layout="Alpha"), fh)
        w.setUpdatesEnabled(False)                      # as _init_session_persistence does
        w._restore_and_enable_autosave()
        assert w._active_layout_path == alpha
    finally:
        w.close()


@pytest.mark.ui
def test_restart_relink_ignores_missing_or_outside_layout(qapp, make_window):
    """'active_layout' naming a layout that is gone, or a path outside layouts/,
    links nothing (autosave then writes only working.json)."""
    import json
    import os
    w = make_window()
    try:
        p = w._project_mgr.active
        outside = os.path.join(p.path, "escape.json")
        with open(outside, "w", encoding="utf-8") as fh:
            json.dump({"layout": {}}, fh)
        for stem in ("Gone", "../escape", None, 7):
            with open(p.working_path, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "devices": [], "dock": {}, "layout": {},
                           "active_layout": stem}, fh)
            w._active_layout_path = p.layout_path("stale")
            w._restore_and_enable_autosave()
            assert w._active_layout_path is None, stem
    finally:
        w.close()


@pytest.mark.ui
def test_project_explorer_groups(qapp, make_window):
    import json
    import os
    w = make_window()
    try:
        nav = w.navigator
        p = w._project_mgr.active
        # the navigator follows the active project and exposes its sections
        assert nav.active_project_name == p.name
        assert nav.section_items("Layouts") == [] and nav.section_items("Recordings") == []
        # drop a layout + a recording bundle on disk → the scan picks them up
        open(p.layout_path("overview"), "w").write("{}")
        run = os.path.join(p.reports_dir, "run_x")
        os.makedirs(run)
        json.dump({"t0": 1000.0, "t1": 1030.0, "sources": [{"key": "a"}]},
                  open(os.path.join(run, "manifest.json"), "w"))
        nav.refresh()                                 # what _switch_project/record call
        assert len(nav.section_items("Layouts")) == 1
        assert len(nav.section_items("Recordings")) == 1
        # curated channels surface as their own section
        p.set_sources([{"key": "dev/p1"}])
        nav.refresh()
        assert len(nav.section_items("Channels")) == 1
    finally:
        w.close()


@pytest.mark.ui
def test_navigator_expands_on_switch_and_folds_by_arrow_only(qapp, make_window):
    """Switching to a project shows the tree EXPANDED (active project + sections),
    and a click on a section/project ROW only selects — it never folds the tree
    (only the expand arrow toggles, handled natively). A click on an inactive
    project row still switches to it."""
    import tempfile
    from qtpy.QtCore import Qt
    w = make_window()
    try:
        nav = w.navigator
        q = w._project_mgr.track(tempfile.mkdtemp(), "Q")
        w._switch_project(q.id)                            # _switch_project rebuilds the nav
        assert nav.is_section_expanded("Layouts")          # comes up expanded (change 3)
        assert nav.is_section_expanded("Channels")
        # a row click does NOT collapse an open section (arrow-only fold — change 4)
        sit = nav._active_section("Layouts")
        assert sit is not None and sit.isExpanded()
        nav._on_clicked(sit)
        assert sit.isExpanded()                            # still open
        sit.setExpanded(False)                             # collapse (as the arrow would)
        nav._on_clicked(sit)
        assert not sit.isExpanded()                        # a row click never re-opens it
        # clicking an INACTIVE project row still switches (deferred via a 0-timer)
        root = nav._tree.invisibleRootItem()
        other = next(root.child(i) for i in range(root.childCount())
                     if (root.child(i).data(0, Qt.UserRole) or {}).get("id") != q.id)
        target = other.data(0, Qt.UserRole)["id"]
        nav._on_clicked(other)
        qapp.processEvents()
        assert w._project_mgr.active.id == target
    finally:
        w.close()


@pytest.mark.ui
def test_project_docs_and_bookmarks(qapp, make_window):
    import os
    w = make_window()
    try:
        nav = w.navigator
        p = w._project_mgr.active
        assert nav.section_items("Docs") == [] and nav.section_items("Bookmarks") == []
        # a reference file dropped in docs/ shows up as an item
        open(os.path.join(p.docs_dir, "notes.txt"), "w").write("hi")
        nav.refresh()
        assert len(nav.section_items("Docs")) == 1
        # bookmark a window (model path; the UI prompts for the name) → item appears
        p.add_window("bakeout", 1000.0, 1600.0)
        nav.refresh()
        assert len(nav.section_items("Bookmarks")) == 1
        # jumping a bookmark parks the timeline on it (re-streams that slice)
        tc = w.time_context
        nav0 = tc.nav
        w._jump_to_window(1000.0, 1600.0)
        assert abs(tc.window[0] - 1000.0) < 1 and abs(tc.window[1] - 1600.0) < 1
        assert tc.following is False and tc.nav == nav0 + 1
        w._remove_bookmark("bakeout")
        nav.refresh()
        assert nav.section_items("Bookmarks") == []
    finally:
        w.close()


@pytest.mark.ui
def test_events_split_recordings_and_tags(qapp):
    from ferrodac.ui.app import CollapsibleGroup, EventsPanel
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import RECORDING
    ms = MarkerModel()
    r = ms.add(100.0, kind=RECORDING, label="REC")    # a slice (span)
    ms.update(r, t_end=160.0)
    ms.add(120.0, label="note")                       # a point in time
    clock = types.SimpleNamespace(rel=lambda t: t)
    panel = EventsPanel(ms, clock)
    try:
        titles = [panel._layout.itemAt(i).widget()._btn.text()
                  for i in range(panel._layout.count())
                  if isinstance(panel._layout.itemAt(i).widget(), CollapsibleGroup)]
        # two distinct sections, not one flat list
        assert any(t.startswith("Recordings") for t in titles)
        assert any(t.startswith("Tags") for t in titles)
    finally:
        panel.deleteLater()


@pytest.mark.ui
def test_zoom_recording_parks_window(qapp, make_window):
    """Zoom on a recording parks the timeline ON its span (and flags navigation)
    so the controller re-streams that slice — not just pans the charts there."""
    import time as _time
    from ferrodac.core.tag import RECORDING
    w = make_window()
    try:
        tc = w.time_context
        assert tc is not None                         # data plane up in tests
        now = _time.time()
        ms = w.dashboard.markers
        r = ms.add(now - 500, kind=RECORDING, label="REC")
        ms.update(r, t_end=now - 200)
        nav0 = tc.nav
        w._zoom_recording(r)
        t0, t1 = tc.window
        assert abs(t0 - (now - 500)) < 1 and abs(t1 - (now - 200)) < 1   # window on the span
        assert tc.following is False                  # parked (not live-following)
        assert tc.nav == nav0 + 1                     # navigation → controller reloads
    finally:
        w.close()


@pytest.mark.ui
def test_jump_to_tag_parks_centered(qapp, make_window):
    """The tag card's ⌖ jump parks a window of the current width centred on the
    point (and flags navigation) so the controller re-streams that slice."""
    import time as _time
    w = make_window()
    try:
        tc = w.time_context
        tc.set_width(300.0)
        now = _time.time()
        ms = w.dashboard.markers
        t = now - 1000
        mid = ms.add(t, label="anomaly")              # a point in time
        nav0 = tc.nav
        w._jump_to_tag(mid)
        t0, t1 = tc.window
        assert t0 <= t <= t1                          # the tag is inside the window
        assert abs((t0 + t1) / 2 - t) < 2             # …centred on it
        assert abs((t1 - t0) - 300.0) < 2             # current width preserved
        assert tc.following is False and tc.nav == nav0 + 1   # parked + navigated
    finally:
        w.close()


@pytest.mark.ui
def test_ribbon_whole_window_drag_translates(qapp):
    """Dragging the WHOLE region commits as a translation ("move"), not a head
    park — so the window keeps its width instead of collapsing onto one line."""
    from ferrodac.ui.timeline import Ribbon
    r = Ribbon(["k"], {"k": []}, 0.0, 1000.0)
    r.getPlotItem().getViewBox().setXRange(0, 1000, padding=0)
    seen = []
    r.windowChanged.connect(lambda a, b, mode: seen.append((a, b, mode)))

    def drag_to(a, b):                                # emulate a release at (a,b)
        r.region.blockSignals(True)
        r.region.setRegion((a, b))
        r.region.blockSignals(False)
        r._on_region_done()

    r.set_window(400.0, 700.0)
    drag_to(200.0, 500.0)                             # both edges −200 → translate
    a, b, mode = seen[-1]
    assert mode == "move" and abs((b - a) - 300.0) < 1e-6   # width preserved, no collapse
    r.set_window(200.0, 500.0)
    drag_to(200.0, 350.0)                             # head in → front
    assert seen[-1][2] == "front"
    r.set_window(200.0, 500.0)
    drag_to(300.0, 500.0)                             # tail in → back
    assert seen[-1][2] == "back"


@pytest.mark.ui
def test_ribbon_min_window_is_zoom_relative(qapp):
    """The timeline window can't be dragged shut (head onto tail), but the floor is
    a fraction of the VISIBLE span — zoom in and you can make a finer window."""
    from ferrodac.ui.timeline import Ribbon
    r = Ribbon(["k"], {"k": []}, 0.0, 1000.0)
    vb = r.getPlotItem().getViewBox()
    vb.setXRange(0, 1000, padding=0)
    r.set_window(200.0, 800.0)
    r.region.setRegion((200.0, 200.5))               # collapse the head onto the tail
    a, b = r.region.getRegion()
    assert b - a >= 0.029 * 1000                      # floored to ~3% of the 1000-wide view
    vb.setXRange(0, 100, padding=0)                   # zoom in 10×
    r.set_window(40.0, 60.0)
    r.region.setRegion((40.0, 40.1))
    a2, b2 = r.region.getRegion()
    assert 0.029 * 100 <= (b2 - a2) < (b - a)         # finer floor when zoomed in


def _ribbon_bars(r):
    import pyqtgraph as pg
    return [it for it in r.getPlotItem().items if isinstance(it, pg.BarGraphItem)]


@pytest.mark.ui
def test_ribbon_one_item_per_source(qapp):
    """Each source row is ONE BarGraphItem holding all its coverage intervals as
    arrays — not one item per interval (20 rows x 1000 intervals used to mean 20k
    scene items, rebuilt on every ~2 s coverage change)."""
    from ferrodac.ui.timeline import Ribbon
    cover = {"a/x": [(0.0, 10.0), (20.0, 30.0), (40.0, 50.0)],
             "b/y": [(5.0, 5.2)]}
    r = Ribbon(["a/x", "b/y"], cover, 0.0, 100.0)
    bars = _ribbon_bars(r)
    assert len(bars) == 2
    assert set(bars) == {r._bars["a/x"], r._bars["b/y"]}
    a = r._bars["a/x"].opts
    assert list(a["x0"]) == [0, 20, 40]
    assert list(a["width"]) == [10, 10, 10]
    assert list(a["y0"]) == pytest.approx([1.15] * 3)          # top row (y=1)
    assert list(r._bars["b/y"].opts["width"]) == [1.0]         # sub-second floored to 1 s
    assert list(r._bars["b/y"].opts["y0"]) == pytest.approx([0.15])


@pytest.mark.ui
def test_ribbon_set_coverage_updates_in_place(qapp):
    """A coverage change updates the changed row's item in place (setOpts) and
    leaves an unchanged row alone; an emptied row is hidden, not destroyed."""
    from ferrodac.ui.timeline import Ribbon
    cover = {"a/x": [(0.0, 10.0), (20.0, 30.0)], "b/y": [(5.0, 9.0)]}
    r = Ribbon(["a/x", "b/y"], cover, 0.0, 100.0)
    ia, ib = r._bars["a/x"], r._bars["b/y"]
    calls = []

    def spy(name, item):
        orig = item.setOpts

        def wrapped(**kw):
            calls.append(name)
            return orig(**kw)
        item.setOpts = wrapped

    spy("a", ia)
    spy("b", ib)
    r.set_coverage({"a/x": [(0.0, 10.0), (20.0, 35.0)], "b/y": [(5.0, 9.0)]})
    assert r._bars["a/x"] is ia and r._bars["b/y"] is ib       # identity preserved
    assert calls == ["a"]                                      # unchanged row untouched
    assert list(ia.opts["width"]) == [10, 15]
    assert len(_ribbon_bars(r)) == 2
    calls.clear()
    r.set_coverage({"a/x": [(0.0, 10.0), (20.0, 35.0)], "b/y": [(5.0, 9.0)]})
    assert calls == []                                         # nothing changed → no-op
    r.set_coverage({"a/x": [(0.0, 10.0), (20.0, 35.0)], "b/y": []})
    assert r._bars["b/y"] is ib and not ib.isVisible()         # emptied → hidden
    assert len(ib.opts["x0"]) == 0
    r.set_coverage({"a/x": [(0.0, 10.0), (20.0, 35.0)], "b/y": [(1.0, 2.0)]})
    assert ib.isVisible() and list(ib.opts["x0"]) == [1.0]


@pytest.mark.ui
def test_ribbon_set_sources_moves_rows(qapp):
    """Reordering the rows moves each source's bars to its new y (same item);
    a source that leaves the row set has its item removed from the plot."""
    from ferrodac.ui.timeline import Ribbon
    cover = {"a/x": [(0.0, 10.0), (20.0, 30.0)], "b/y": [(5.0, 9.0)]}
    r = Ribbon(["a/x", "b/y"], cover, 0.0, 100.0)
    ia, ib = r._bars["a/x"], r._bars["b/y"]
    assert list(ia.opts["y0"]) == pytest.approx([1.15, 1.15])
    r.set_sources(["b/y", "a/x"], cover)                       # reversed
    assert r._bars["a/x"] is ia and r._bars["b/y"] is ib
    assert list(ia.opts["y0"]) == pytest.approx([0.15, 0.15])  # a/x now the bottom row
    assert list(ib.opts["y0"]) == pytest.approx([1.15])        # b/y now the top row
    r.set_sources(["b/y"], cover)                              # a/x left the set
    assert "a/x" not in r._bars
    assert _ribbon_bars(r) == [ib]
    assert list(ib.opts["y0"]) == pytest.approx([0.15])


@pytest.mark.ui
def test_ribbon_large_coverage_fast(qapp):
    """20 sources x 1000 intervals: a coverage change is a handful of array
    updates, not 20k item rebuilds (used to take about a minute per change)."""
    import time
    from ferrodac.ui.timeline import Ribbon
    rows = [f"dev/s{i}" for i in range(20)]
    cov = {k: [(j * 10.0, j * 10.0 + 5.0) for j in range(1000)] for k in rows}
    grown = {k: v + [(10_000.0, 10_005.0)] for k, v in cov.items()}
    r = Ribbon(rows, {k: [] for k in rows}, 0.0, 10_010.0)
    t = time.perf_counter()
    r.set_coverage(cov)                                        # first fill
    r.set_coverage(grown)                                      # live growth tick
    dt = time.perf_counter() - t
    assert dt < 0.5, f"set_coverage on 20x1000 took {dt:.2f} s"
    assert len(_ribbon_bars(r)) == 20


@pytest.mark.ui
def test_timeline_respects_channel_lens(qapp, make_window):
    """The Timeline's source list shows the project's curated channels (like the
    Sources panel), with an "All" toggle to widen to everything."""
    from qtpy.QtCore import Qt
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        for key in ("mg/ch1", "mg/ch2", "psu/v"):       # three live channels
            w.dashboard._sources[key] = SourcePort(key, key.split("/")[-1],
                                                    "float", "", "dev", "device")
        w._project_mgr.active.set_sources([{"key": "mg/ch1"}])   # curate one
        w._open_timeline()
        qapp.processEvents()
        tl = w._timeline_win
        shown = {tl._src_list.item(i).data(Qt.UserRole)
                 for i in range(tl._src_list.count())}
        assert shown == {"mg/ch1"}                       # lens: only the curated channel
        tl._all_chk.setChecked(True)                     # "All" → widen to everything
        qapp.processEvents()
        shown_all = {tl._src_list.item(i).data(Qt.UserRole)
                     for i in range(tl._src_list.count())}
        assert {"mg/ch1", "mg/ch2", "psu/v"} <= shown_all
    finally:
        w.close()


@pytest.mark.ui
def test_timeline_opens_on_parked_window(qapp, make_window):
    """Opening the Timeline while parked (e.g. after Zoom-to-recording) keeps that
    window and frames the ribbon on it — it must not snap back to the live edge."""
    import time as _time
    w = make_window()
    try:
        tc = w.time_context
        now = _time.time()
        tc.park_window(now - 500, now - 200)          # where Zoom-to-recording lands
        a, b = tc.window
        w._open_timeline()
        qapp.processEvents()
        assert tc.following is False                   # didn't jump back to live
        assert abs(tc.window[0] - a) < 1 and abs(tc.window[1] - b) < 1   # same window
        # the ribbon view frames the parked window (region on screen, not off to the side)
        (vx0, vx1), _ = w._timeline_win.ribbon.getPlotItem().getViewBox().viewRange()
        assert vx0 <= a + 1 and vx1 >= b - 1
    finally:
        w.close()


@pytest.mark.ui
def test_autorange_ignores_markers(qapp):
    """The "A" auto-range fits the DATA — tags/recordings are annotations and must
    not drag the time axis open (ignoreBounds on the marker items)."""
    from ferrodac.ui.panels import ChartPanel
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import RECORDING
    p = ChartPanel()
    src = types.SimpleNamespace(name="p", label="p", unit="mbar", dtype="float")
    p.add_source("k", src)
    p.feed([types.SimpleNamespace(key="k", t=1000.0 + i, value=1.0 + i, status=0)
            for i in range(11)])                     # data lives in t ∈ [1000, 1010]
    ms = MarkerModel()
    ms.add(50000.0, label="far tag")                 # a point far in the future
    r = ms.add(60000.0, kind=RECORDING, label="REC")  # a span far away too
    ms.update(r, t_end=61000.0)
    p.attach_session(types.SimpleNamespace(), ms)
    vb = p.plot.getViewBox()
    vb.autoRange()
    (xlo, xhi), _ = vb.viewRange()
    assert xhi < 2000, "marker dragged the time axis open"   # ~1010, not 50000/60000
    assert xlo > 500


@pytest.mark.ui
def test_zoom_time_uses_correct_axis(qapp):
    """Zoom-to-recording / jump-to-tag frames each panel's OWN time axis: a chart's
    X, a waterfall's Y (its X is m/z) — not blindly X everywhere (which jammed
    epoch time onto the waterfall's m/z axis and missed the target)."""
    from ferrodac.ui.panels import ChartPanel, WaterfallPanel
    c = ChartPanel()
    c.add_source("k", types.SimpleNamespace(name="p", label="p", unit="", dtype="float"))
    c.feed([types.SimpleNamespace(key="k", t=1000.0 + i, value=1.0 + i, status=0)
            for i in range(11)])
    c.zoom_time(1002.0, 1006.0)
    (cx0, cx1), _ = c.plot.getViewBox().viewRange()
    assert cx0 <= 1002.5 and cx1 >= 1005.5            # chart: X framed to the time window
    wf = WaterfallPanel()
    wf.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    wf._src_key = "k"
    x = np.linspace(1, 50, 64)
    t0 = 1_000_000.0
    wf.set_window(t0, t0 + 600)
    wf.feed([_scan(t0 + i * 30, x) for i in range(11)])
    wf.zoom_time(t0 + 100, t0 + 300)
    (wx0, wx1), (wy0, wy1) = wf.plot.getViewBox().viewRange()
    assert wx1 < 1000                                 # m/z axis untouched (NOT epoch time)
    assert abs(wy0 - (t0 + 100)) < 30 and abs(wy1 - (t0 + 300)) < 30   # Y framed to the window


@pytest.mark.ui
def test_zoom_to_frames_a_chart_exactly_and_a_waterfall_by_its_time_axis(qapp):
    """Bookmarks, jump-to-tag, zoom-to-recording and a campaign landing call
    Dashboard.zoom_to: a chart frames the window EXACTLY (frame_window, no padding —
    the line reaches the plot's edges, DESIGN §22 I-15); a waterfall frames its
    time (Y) axis as before."""
    from ferrodac.ui.panels import ChartPanel, WaterfallPanel
    from ferrodac.ui.workspace import Dashboard
    c = ChartPanel()
    c.add_source("k", types.SimpleNamespace(name="p", label="p", unit="", dtype="float"))
    c.feed([types.SimpleNamespace(key="k", t=1000.0 + i, value=1.0 + i, status=0)
            for i in range(11)])
    wf = WaterfallPanel()
    wf.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    t0 = 1_000_000.0
    wf.set_window(t0, t0 + 600)
    Dashboard.zoom_to(types.SimpleNamespace(_panels={"c": c, "w": wf}), 1002.0, 1006.0)
    (cx0, cx1), _ = c.plot.getViewBox().viewRange()
    assert (cx0, cx1) == pytest.approx((1002.0, 1006.0), abs=1e-6)
    (wx0, wx1), (wy0, wy1) = wf.plot.getViewBox().viewRange()
    assert wx1 < 1000                                  # m/z axis untouched (not epoch time)
    assert abs(wy0 - 1002.0) < 1.0 and abs(wy1 - 1006.0) < 1.0


@pytest.mark.ui
def test_waterfall_markers_draggable_and_levels_lock(qapp):
    """On a waterfall the time axis is Y: tag/recording markers are draggable there
    once the tag lock is off (drag retimes them; tests/test_tag_lock.py covers the
    lock), and a user-set colour range isn't reset by every tick."""
    from ferrodac.ui.taglock import tag_lock
    tag_lock().set_locked(False)
    try:
        _waterfall_markers_draggable_and_levels_lock()
    finally:
        tag_lock().set_locked(True)


def _waterfall_markers_draggable_and_levels_lock():
    from ferrodac.ui.panels import WaterfallPanel
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import RECORDING
    p = WaterfallPanel()
    p.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    p._src_key = "k"
    x = np.linspace(1, 50, 32)
    t0 = 1_000_000.0
    p.set_window(t0, t0 + 600)
    p.feed([_scan(t0 + i * 30, x) for i in range(11)])
    ms = MarkerModel()
    tag = ms.add(t0 + 100, label="note")
    rec = ms.add(t0 + 200, kind=RECORDING, label="REC")
    ms.update(rec, t_end=t0 + 400)
    p.attach_session(types.SimpleNamespace(), ms)
    line, region = p._marker_lines[tag], p._marker_lines[rec]
    assert line.movable and region.movable                # draggable on the time (Y) axis
    line.setValue(t0 + 150); p._on_marker_drag(tag)       # drag the tag → retime it
    assert abs(ms.get(tag).t - (t0 + 150)) < 1e-6
    region.setRegion((t0 + 250, t0 + 500)); p._on_region_drag(rec)   # drag the span edges
    assert abs(ms.get(rec).t - (t0 + 250)) < 1e-6 and abs(ms.get(rec).t_end - (t0 + 500)) < 1e-6
    # a data tick must NOT snap the markers back (they sync on change, not per tick)
    p.feed([_scan(t0 + 330, x)])
    assert abs(line.value() - (t0 + 150)) < 1e-6
    # the colour range, once the user sets it, survives data ticks (no reset)
    p._bar.setLevels((0.2, 0.8)); p._on_levels_changed()
    p.feed([_scan(t0 + 360, x)])
    assert p._levels_locked and tuple(round(v, 2) for v in p.img.levels) == (0.2, 0.8)


@pytest.mark.ui
def test_waterfall_autorange_ignores_markers(qapp):
    """Same as the chart, but the waterfall carries markers on its TIME (Y) axis —
    a far tag/recording must not drag that axis open on "A"."""
    from ferrodac.ui.panels import WaterfallPanel
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import RECORDING
    p = WaterfallPanel()
    p.add_source("k", types.SimpleNamespace(name="spec", unit="", dtype="trace"))
    p._src_key = "k"
    x = np.linspace(1, 50, 64)
    t0 = 1_000_000.0
    p.feed([_scan(t0 + i * 30, x) for i in range(11)])   # scans over t ∈ [t0, t0+300]
    ms = MarkerModel()
    ms.add(t0 + 100_000.0, label="far tag")              # ~28 h later
    r = ms.add(t0 + 200_000.0, kind=RECORDING, label="REC")
    ms.update(r, t_end=t0 + 201_000.0)
    p.attach_session(types.SimpleNamespace(), ms)
    vb = p.plot.getViewBox()
    vb.autoRange()
    _, (ylo, yhi) = vb.viewRange()
    assert yhi < t0 + 5000, "marker dragged the time (Y) axis open"   # ~t0+300, not +200000
    assert ylo > t0 - 5000


@pytest.mark.ui
def test_hub_project_incoming_appears_and_clears(qapp, make_window):
    """A project record arriving from the hub materialises into the ProjectManager
    (as a hub project) and shows in the Projects dock; a disconnect keeps it, as an
    offline copy (DESIGN §20.1)."""
    w = make_window()
    try:
        mgr = w._project_mgr
        assert w.hub._project_mgr is mgr            # the app wired hub-project sync
        n0 = len(mgr.projects())
        rec = {"id": "hubX", "name": "Shared X", "version": 1,
               "sources": ["mg/ch1"], "windows": [], "layouts": {}, "deleted": False}
        w.hub._on_project_gui(rec)                  # the queued _project signal path
        hp = mgr.get("hubX")
        assert hp is not None and hp.is_hub and hp.name == "Shared X"
        assert len(mgr.projects()) == n0 + 1
        assert "hubX" in w.navigator.project_ids()         # the navigator shows it
        # a newer version edits in place (LWW); a stale one is ignored
        w.hub._on_project_gui({**rec, "name": "Shared X2", "version": 2})
        assert mgr.get("hubX").name == "Shared X2"
        # disconnect → hub projects stay, offline (their folders are local copies)
        w.hub.disconnect()
        assert mgr.get("hubX") is not None and not mgr.is_on_hub("hubX")
        assert "hubX" in w.navigator.project_ids()
    finally:
        w.close()


@pytest.mark.ui
def test_hub_layout_live_sync(qapp, make_window):
    """An OPEN named layout on a hub project syncs live (autosave republishes the
    record); a working-layout-only autosave stays local (not in the shared record)."""
    w = make_window()
    try:
        mgr = w._project_mgr
        w.hub._viewer = _inert_hub_client()
        pushed = []
        w.hub.publish_project = lambda rec: pushed.append(rec)
        hp = mgr.apply_hub_record({"id": "h1", "name": "H", "version": 1,
                                   "sources": [], "windows": [], "layouts": {},
                                   "deleted": False})
        mgr.set_active("h1")
        # no named layout open → working autosave does NOT push (working stays local)
        w._active_layout_path = None
        w._do_autosave()
        assert pushed == []
        # a named layout open (made as Add layout makes one: written from the
        # dashboard, then bound — an autosave never writes a content change over a
        # shared layout the dashboard did not load) → autosave writes it AND pushes a
        # version-bumped record
        w._write_session(hp.layout_path("shared"))
        w._active_layout_path = hp.layout_path("shared")
        v = hp.version
        w._do_autosave()
        assert pushed and pushed[-1]["version"] == v + 1
        assert "shared" in pushed[-1]["layouts"]      # the live layout blob went up
        # an autosave that leaves the layout as it was pushes no new version
        w._do_autosave()
        assert len(pushed) == 1 and hp.version == v + 1
    finally:
        w.close()


@pytest.mark.ui
def test_hub_project_share_and_republish(qapp, make_window):
    """Sharing a local project MOVES it to the hub (publishes its record, untracks
    the local entry); editing a hub project republishes a version-bumped record."""
    import tempfile
    w = make_window()
    try:
        mgr = w._project_mgr
        w.hub._viewer = _inert_hub_client()   # pretend connected
        pushed = []
        w.hub.publish_project = lambda rec: pushed.append(rec)
        local = mgr.track(tempfile.mkdtemp(), "ToShare")
        local.add_window("w", 1.0, 2.0)
        w._share_project(local.id)
        _wait_tasks(w, qapp)                                 # commit runs off the GUI thread
        hp = mgr.get(local.id)
        assert hp is not None and hp.is_hub                  # now a ☁ project
        assert local.id not in mgr._by_id                    # local entry untracked
        assert pushed[-1]["id"] == local.id
        assert pushed[-1]["windows"][0]["name"] == "w"       # the lens/bookmarks went up
        # an edit to the active hub project pushes a bumped record
        mgr.set_active(hp.id)
        before = hp.version
        w._republish_active_if_hub()
        assert pushed[-1]["version"] == before + 1
    finally:
        w.close()


def test_editor_args_template():
    from ferrodac.ui.app import _editor_args
    assert _editor_args("konsole -e nvim {file}", "/a/b.md") == \
        ["konsole", "-e", "nvim", "/a/b.md"]
    assert _editor_args("code", "/a/b.md") == ["code", "/a/b.md"]        # appended
    assert _editor_args("gvim '{file}'", "/x y.md") == ["gvim", "/x y.md"]  # path w/ space
    assert _editor_args("", "/a/b.md") == []                             # blank → none


@pytest.mark.ui
def test_open_doc_external_uses_configured_command(qapp, monkeypatch, make_window):
    """↗ Open externally runs the CONFIGURED editor command directly (no OS chooser)."""
    from ferrodac.ui._common import app_settings
    w = make_window()
    try:
        app_settings().setValue("editor/command", "konsole -e nvim {file}")
        launched = {}
        monkeypatch.setattr("subprocess.Popen", lambda args, **kw: launched.update(args=args))
        w._open_doc_external("/proj/README.md")
        assert launched["args"] == ["konsole", "-e", "nvim", "/proj/README.md"]
        # blank command → falls back to the OS open (no subprocess)
        app_settings().setValue("editor/command", "")
        launched.clear()
        revealed = {}
        monkeypatch.setattr(w, "_reveal_path", lambda p: revealed.update(p=p))
        w._open_doc_external("/proj/README.md")
        assert launched == {} and revealed["p"] == "/proj/README.md"
    finally:
        app_settings().remove("editor/command")
        w.close()


@pytest.mark.ui
def test_gui_thread_gc(qapp, monkeypatch):
    """The segfault fix: automatic GC is disabled (so it never runs on a worker
    thread and frees a QObject-with-timer cross-thread), and collection is drained
    from a GUI-thread timer instead."""
    import gc
    from ferrodac import diagnostics
    was = gc.isenabled()
    session_timer = diagnostics._gc_timer   # the qapp fixture's collector
    timer = None
    try:
        timer = diagnostics.install_gui_thread_gc(500)
        assert not gc.isenabled()       # no cyclic GC on a worker thread, ever
        assert timer.isActive()         # …collected on the GUI thread instead
    finally:
        if timer is not None:
            timer.stop()
        diagnostics._gc_timer = session_timer   # it keeps collecting for the session
        if was:
            gc.enable()


@pytest.mark.ui
def test_docs_dock_is_lazy(qapp, make_window):
    """The Docs dock exists but its QtWebEngine view is NOT created until shown —
    so launch + the UI suite don't spin up Chromium per window."""
    w = make_window()
    try:
        assert hasattr(w, "docs_dock")
        assert not w.docs_dock.isVisible()        # hidden by default
        assert w._docs_view is None               # lazy: no WebEngine instantiated
    finally:
        w.close()


@pytest.mark.ui
def test_docs_dock_renders_active_readme(qapp, make_window):
    """Opening the Docs dock lazily builds the view, bootstraps the active project's
    README.md, and renders it (the integration the user sees)."""
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    import os
    import time
    w = make_window()
    try:
        w._ensure_docs_view()                     # what first-show triggers
        assert w._docs_view is not None
        p = w._project_mgr.active
        assert os.path.exists(os.path.join(p.path, "README.md"))   # bootstrapped
        out = {"html": ""}
        end = time.time() + 30
        while time.time() < end:
            w._docs_view.view.page().runJavaScript(
                "var d=document.getElementById('doc'); d?d.innerHTML:''",
                lambda h: out.__setitem__("html", h or ""))
            for _ in range(20):
                qapp.processEvents()
                time.sleep(0.02)
            if p.name in out["html"]:
                break
        assert p.name in out["html"], "active project README did not render"
    finally:
        w.close()


@pytest.mark.ui
def test_device_qualified_label(qapp):
    from ferrodac.ui.workspace import SourcePort
    assert SourcePort("u/v", "Voltage", "float", "V", "PSU 1", "device").label == "Voltage · PSU 1"
    # device already in the name → no redundant qualifier
    assert SourcePort("u/v", "PSU 1 Voltage", "float", "V", "PSU 1", "device").label == "PSU 1 Voltage"
    # historic now device-qualifies from its stored device record; unknown → bare
    assert SourcePort("h/x", "spectrum", "trace", "", "Sim RGA", "historic").label == "spectrum · Sim RGA"
    assert SourcePort("h/x", "spectrum", "trace", "", "", "historic").label == "spectrum"


@pytest.mark.ui
def test_bars_panel_routes_scalars(qapp):
    """The generic Bars widget shows each routed scalar source as a labeled bar —
    the gas display's rendering, decoupled from gas (route any floats)."""
    from ferrodac.ui.panels import BarsPanel
    p = BarsPanel()
    p.add_source("a/x", types.SimpleNamespace(name="X", label="X", unit="", dtype="float"))
    p.add_source("b/y", types.SimpleNamespace(name="Y", label="Y", unit="", dtype="float"))
    try:
        p.feed([types.SimpleNamespace(key="a/x", t=1.0, value=3.0, status=0),
                types.SimpleNamespace(key="b/y", t=1.0, value=7.0, status=0)])
        assert [float(h) for h in p._view._bars.opts["height"]] == [3.0, 7.0]
        p.remove_source("a/x")                       # unrouting drops its bar
        assert [float(h) for h in p._view._bars.opts["height"]] == [7.0]
    finally:
        p.deleteLater()


@pytest.mark.ui
def test_panel_export_items(qapp):
    """Every plot panel exposes a renderable export_item (chart/spectrum/waterfall, and
    the combined specwf via its GraphicsLayout); non-plot panels return None."""
    import os
    import tempfile
    from pyqtgraph.exporters import ImageExporter
    from ferrodac.ui.panels import (ChartPanel, SpectrumPanel, WaterfallPanel,
                                     SpectrumWaterfallPanel, BarsPanel,
                                     CompositionPanel, NumericPanel)
    d = tempfile.mkdtemp()
    for name, cls in (("chart", ChartPanel), ("spectrum", SpectrumPanel),
                      ("waterfall", WaterfallPanel), ("specwf", SpectrumWaterfallPanel),
                      ("bars", BarsPanel), ("composition", CompositionPanel)):
        p = cls()
        p.resize(400, 240)
        try:
            item = p.export_item()
            assert item is not None, name
            png = os.path.join(d, name + ".png")
            ex = ImageExporter(item)
            ex.parameters()["width"] = 600
            ex.export(png)
            assert os.path.exists(png) and os.path.getsize(png) > 0, name
        finally:
            p.deleteLater()
    assert NumericPanel().export_item() is None        # not a plot → nothing to export


@pytest.mark.ui
def test_project_git_commit_and_history(qapp, make_window):
    """Project git history (§8.2): a manual checkpoint commits the active project, the
    debounced doc-edit commit fires, and the History dialog lists commits."""
    import os
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    w = make_window()
    try:
        p = w._project_mgr.active
        w._commit_project("First checkpoint")           # boundary/manual commit
        _wait_tasks(w, qapp)                             # commit runs off the GUI thread
        repo = ProjectRepo(p.path)
        assert repo.is_repo()
        msgs = [h["message"] for h in repo.log()]
        assert "First checkpoint" in msgs
        # the debounced doc-edit path commits with its pending message
        with open(os.path.join(p.path, "notes.md"), "w") as fh:
            fh.write("# notes\n")
        w._schedule_project_commit("Edited documents")
        w._do_scheduled_commit()                         # fire the debounce immediately
        _wait_tasks(w, qapp)
        assert "Edited documents" in [h["message"] for h in repo.log()]
        # the history dialog lists them (newest first)
        dlg = HistoryDialog(repo, p.name, None)
        try:
            assert dlg._list.count() >= 2
            assert "Edited documents" in dlg._list.item(0).text()
        finally:
            dlg.deleteLater()
    finally:
        w.close()


@pytest.mark.ui
def test_commit_project_runs_off_gui_thread(qapp, monkeypatch, make_window):
    """A boundary commit (recording saved, named layout, checkpoint) never blocks the
    GUI thread: committing a big export took over a second there. The commit runs on
    a worker; the status bar reports it when it lands."""
    import threading
    import time
    from ferrodac.core.projectgit import ProjectRepo
    w = make_window()
    try:
        seen = []

        def slow_commit(self, message, author=None):
            seen.append((threading.current_thread(), message))
            time.sleep(0.3)                              # a slow `git add -A`
            return "c0ffee" * 6 + "abcd"
        monkeypatch.setattr(ProjectRepo, "commit", slow_commit)
        shown = []
        w.statusBar().messageChanged.connect(shown.append)
        t0 = time.monotonic()
        w._commit_project("Recorded run_x")
        assert time.monotonic() - t0 < 0.1               # returned at once
        _wait_tasks(w, qapp)
        assert len(seen) == 1 and seen[0][1] == "Recorded run_x"
        assert seen[0][0] is not threading.main_thread()
        assert "✔ Recorded run_x  (c0ffeec0)" in shown   # reported when it landed
    finally:
        w.close()


@pytest.mark.ui
def test_commit_project_reports_failure(qapp, monkeypatch, make_window):
    """A refused or failed boundary commit tells the operator why (status bar)."""
    from ferrodac.core.projectgit import ProjectRepo
    w = make_window()
    try:
        def refused(self, message, author=None):
            self.last_error = "unresolved merge — resolve it with git first"
            return None
        monkeypatch.setattr(ProjectRepo, "commit", refused)
        shown = []
        w.statusBar().messageChanged.connect(shown.append)
        w._commit_project("Layout: L")
        _wait_tasks(w, qapp)
        assert ("Project history not saved: unresolved merge — resolve it with git "
                "first") in shown
    finally:
        w.close()


# -- re-sliced clips (SP-9): no orphaned / needless clip files ------------------------

def _media_tag(w, rel, rec_mid="", t=10.0, t_end=20.0):
    from ferrodac.core.tag import MEDIA
    return w.dashboard.markers.add(
        t, t_end=t_end, kind=MEDIA, label="clip",
        payload={"file": rel, "files": [rel], "source": "cam/frame", "format": "mp4",
                 "clip": "documentation", "rec_mid": rec_mid})


def _touch(path, data=b"clip"):
    import os
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


@pytest.mark.ui
def test_reslice_deletes_superseded_clip(qapp, make_window):
    """A clip file no tag references any more (re-sliced away) is deleted."""
    import os
    w = make_window()
    try:
        proj = w._project_mgr.active.path
        c1 = os.path.join(proj, "media", "c1.mp4")
        _touch(c1)
        _touch(os.path.join(proj, "media", "c2.mp4"))
        _media_tag(w, "media/c2.mp4")                    # the tag now points at c2
        assert w._delete_unreferenced_media(proj, {"media/c1.mp4"}) == ["media/c1.mp4"]
        assert not os.path.exists(c1)
        assert os.path.exists(os.path.join(proj, "media", "c2.mp4"))
    finally:
        w.close()


@pytest.mark.ui
def test_reslice_keeps_clip_referenced_elsewhere(qapp, make_window):
    """A file another tag still references, a deleted tag included (its tombstone can
    still sync or be restored), is kept."""
    import os
    w = make_window()
    try:
        proj = w._project_mgr.active.path
        shared = os.path.join(proj, "media", "shared.mp4")
        gone = os.path.join(proj, "media", "gone.mp4")
        _touch(shared)
        _touch(gone)
        _media_tag(w, "media/new.mp4")
        _media_tag(w, "media/shared.mp4")                # a second tag uses the file
        w.dashboard.markers.remove(_media_tag(w, "media/gone.mp4"))   # tombstoned
        assert w._delete_unreferenced_media(
            proj, {"media/shared.mp4", "media/gone.mp4"}) == []
        assert os.path.exists(shared) and os.path.exists(gone)
    finally:
        w.close()


@pytest.mark.ui
def test_reslice_ignores_escaping_paths(qapp, make_window):
    """Only files inside the project's media/ are ever deleted: '../x' escapes and
    non-media project files named by a (synced, possibly hostile) payload survive."""
    import os
    w = make_window()
    try:
        proj = w._project_mgr.active.path
        outside = os.path.join(os.path.dirname(proj), "outside.mp4")
        _touch(outside)
        try:
            meta = os.path.join(proj, "project.json")
            assert os.path.exists(meta)
            assert w._delete_unreferenced_media(
                proj, {"../outside.mp4", "project.json", "media/../project.json"}) == []
            assert os.path.exists(outside) and os.path.exists(meta)
        finally:
            os.remove(outside)
    finally:
        w.close()


class _CountingMaterializer:
    """Stands in for ClipMaterializer: records calls; optionally writes a new clip."""

    def __init__(self, proj=None, new_rel=None):
        self.calls, self._proj, self._new = [], proj, new_rel

    def materialize(self, cam, t0, t1, label):
        import os
        self.calls.append((cam, t0, t1))
        if self._new is None:
            return None
        path = os.path.join(self._proj, self._new)
        _touch(path, b"re-sliced")
        return {"file": self._new, "files": [self._new], "path": path}


def _settle(w, qapp, secs=1.0):
    import time
    deadline = time.time() + secs                        # > the 700 ms re-slice debounce
    while time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    _wait_tasks(w, qapp)


@pytest.mark.ui
def test_no_reslice_when_span_unchanged(qapp, make_window):
    """An edit that keeps the recording's span (a comment, the export setting run_dir)
    does not re-slice its clips — that used to write a duplicate clip every time."""
    from ferrodac.core.tag import RECORDING
    w = make_window()
    try:
        assert w._video_store is not None                # tag_changed → re-slice wired
        w._video_store = object()
        mat = _CountingMaterializer()
        w._clip_materializer = lambda *_a: mat
        mk = w.dashboard.markers
        rec = mk.add(10.0, t_end=20.0, kind=RECORDING)
        _media_tag(w, "media/c.mp4", rec_mid=rec)
        mk.update(rec, comment="x")
        mk.update(rec, run_dir="reports/run_x")
        _settle(w, qapp)
        assert mat.calls == []
    finally:
        w.close()


@pytest.mark.ui
def test_reslice_on_span_change_replaces_and_deletes_old_clip(qapp, make_window):
    """Moving the recording re-slices its clip over the new span, re-points the tag and
    deletes the superseded file."""
    import os
    from ferrodac.core.tag import RECORDING
    w = make_window()
    try:
        proj = w._project_mgr.active.path
        old = os.path.join(proj, "media", "old.mp4")
        _touch(old)
        w._video_store = object()
        mat = _CountingMaterializer(proj, "media/new.mp4")
        w._clip_materializer = lambda *_a: mat
        mk = w.dashboard.markers
        rec = mk.add(10.0, t_end=20.0, kind=RECORDING)
        tag = _media_tag(w, "media/old.mp4", rec_mid=rec)
        mk.update(rec, t=12.0)
        _settle(w, qapp)
        assert mat.calls == [("cam", 12.0, 20.0)]
        m = mk.get(tag)
        assert (m.t, m.t_end) == (12.0, 20.0)
        assert m.payload["file"] == "media/new.mp4"
        assert m.payload["files"] == ["media/new.mp4"]
        assert not os.path.exists(old)
        assert os.path.exists(os.path.join(proj, "media", "new.mp4"))
    finally:
        w.close()


@pytest.mark.ui
def test_reslice_keeps_old_clip_when_new_lands_elsewhere(qapp, tmp_path, make_window):
    """The superseded file is only deleted when its replacement is inside the
    project's media/ — never on the word of a clip written somewhere else."""
    import os
    from ferrodac.core.tag import RECORDING
    w = make_window()
    try:
        proj = w._project_mgr.active.path
        old = os.path.join(proj, "media", "old.mp4")
        _touch(old)
        w._video_store = object()
        mat = _CountingMaterializer(str(tmp_path), "media/new.mp4")
        w._clip_materializer = lambda *_a: mat
        mk = w.dashboard.markers
        rec = mk.add(10.0, t_end=20.0, kind=RECORDING)
        _media_tag(w, "media/old.mp4", rec_mid=rec)
        mk.update(rec, t=12.0)
        _settle(w, qapp)
        assert mat.calls == [("cam", 12.0, 20.0)]
        assert os.path.exists(old)
    finally:
        w.close()


class _BlockingVideoStore:
    """An ambient VideoStore stand-in whose segment lookup (run by the re-slice off the
    GUI thread) waits for `go`, then reports one existing segment file."""

    def __init__(self, seg):
        import threading
        self.go, self._seg = threading.Event(), seg

    def segments_overlapping(self, cam, t0, t1):
        self.go.wait(10)
        return [{"path": self._seg}]


@pytest.mark.ui
def test_reslice_stays_in_its_project_across_a_switch(qapp, tmp_path, make_window):
    """A project switch while a re-slice runs must not split it across projects: the
    new clip lands in the project the tag and the old file belong to (so deleting the
    superseded file leaves the tag pointing at a clip that exists)."""
    import os
    from ferrodac.core.tag import RECORDING
    w = make_window()
    seg = tmp_path / "segment.mp4"
    seg.write_bytes(b"ambient segment")
    store = _BlockingVideoStore(str(seg))
    try:
        p1 = w._project_mgr.active.path
        old = os.path.join(p1, "media", "old.mp4")
        _touch(old)
        w._video_store = store
        mk = w.dashboard.markers
        rec = mk.add(10.0, t_end=20.0, kind=RECORDING)
        tag = _media_tag(w, "media/old.mp4", rec_mid=rec)
        mk.update(rec, t=12.0)
        w._clip_rematerialize_pending[rec].stop()       # drive the re-slice directly
        w._do_rematerialize(rec)                        # blocked in the worker
        other = w._project_mgr.track(str(tmp_path / "other"), "Other")
        w._switch_project(other.id)
        store.go.set()
        _settle(w, qapp)
        m = mk.get(tag)
        new = m.payload["file"]
        assert new != "media/old.mp4" and (m.t, m.t_end) == (12.0, 20.0)
        assert os.path.exists(os.path.join(p1, new))    # the tag's clip exists, in P1
        assert not os.path.exists(os.path.join(other.path, new))
        assert not os.path.exists(old)                  # superseded + unreferenced
    finally:
        store.go.set()
        w.close()


class _GatedMaterializer:
    """A ClipMaterializer stand-in whose materialize() (run off the GUI thread) waits
    on a per-t0 Event, then writes a clip named after its t0."""

    def __init__(self, proj, t0s):
        import threading
        self._proj = proj
        self.gates = {t0: threading.Event() for t0 in t0s}

    def materialize(self, cam, t0, t1, label):
        import os
        self.gates[t0].wait(10)
        rel = f"media/clip_{t0:g}.mp4"
        path = os.path.join(self._proj, rel)
        _touch(path, b"re-sliced")
        return {"file": rel, "files": [rel], "path": path}


@pytest.mark.ui
@pytest.mark.parametrize("order", [(12.0, 14.0), (14.0, 12.0)],
                         ids=["older-finishes-first", "newer-finishes-first"])
def test_overlapping_reslices_leave_one_current_clip(qapp, order, make_window):
    """Two re-slices of one recording in flight at once (the marker moved again while
    ffmpeg ran), finishing in either order: the stale one neither re-points the tag nor
    leaves its clip behind, and the current one deletes the clip the tag really held —
    media/ ends with exactly the tag's clip, over the marker's span."""
    import os
    from ferrodac.core.tag import RECORDING
    w = make_window()
    mat = None
    try:
        proj = w._project_mgr.active.path
        _touch(os.path.join(proj, "media", "old.mp4"))
        w._video_store = object()
        mat = _GatedMaterializer(proj, (12.0, 14.0))
        w._clip_materializer = lambda *_a: mat
        mk = w.dashboard.markers
        rec = mk.add(10.0, t_end=20.0, kind=RECORDING)
        tag = _media_tag(w, "media/old.mp4", rec_mid=rec)
        for t in (12.0, 14.0):
            mk.update(rec, t=t)
            w._clip_rematerialize_pending[rec].stop()   # drive the re-slice directly
            w._do_rematerialize(rec)                    # blocked in the worker

        def reslicing():
            return [k for k in w._tasks.active() if k.title == "Re-slicing clips"]

        assert len(reslicing()) == 2
        mat.gates[order[0]].set()
        assert _process_until(qapp, lambda: len(reslicing()) == 1, timeout=10)
        mat.gates[order[1]].set()
        _wait_tasks(w, qapp)
        m, r = mk.get(tag), mk.get(rec)
        assert (m.t, m.t_end) == (r.t, r.t_end) == (14.0, 20.0)
        assert sorted(os.listdir(os.path.join(proj, "media"))) == ["clip_14.mp4"]
        assert m.payload["file"] == "media/clip_14.mp4"
        assert m.payload["files"] == ["media/clip_14.mp4"]
    finally:
        if mat is not None:
            for g in mat.gates.values():
                g.set()
        w.close()


@pytest.mark.ui
def test_collab_recognises_cloned_hub_project(qapp, tmp_path, make_window):
    """Docs collab must turn on for a LOCAL working copy of a shared project (a clone),
    not only a ☁ HubProject — the dedup made is_hub False, which used to disable it."""
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    from ferrodac.core.projects import Project
    w = make_window()
    try:
        w._ensure_docs_view()
        rec = {"id": "HUBX", "name": "Shared", "version": 1, "sources": [], "windows": [],
               "layouts": {}, "deleted": False}
        w._project_mgr.apply_hub_record(rec)                  # the ☁ cache
        local = Project(str(tmp_path / "clone"))
        local.apply_record(rec)
        w._project_mgr.track(str(tmp_path / "clone"))         # the local working copy
        w._project_mgr.set_active("HUBX")
        assert not w._project_mgr.active.is_hub               # it's local now…
        w.hub._viewer = _inert_hub_client()   # pretend connected
        # follow the switch to its README, as _switch_project does (the room is the
        # OPEN doc's — the previous project's README would get none)
        w._open_active_doc()
        assert w._docs_view.path == local.readme_path
        assert w._docs_view._doc_id == "HUBX::README.md"      # …yet collab is enabled
    finally:
        w.close()


@pytest.mark.ui
def test_push_on_share(qapp, tmp_path, monkeypatch, make_window):
    """Sharing commits + (once the hub provisions a repo) pushes the project's content,
    so a collaborator clones the real thing — not an empty repo."""
    import os
    import subprocess
    w = make_window()
    try:
        local = w._project_mgr.track(str(tmp_path / "proj"), "ToShare")
        with open(os.path.join(local.path, "notes.md"), "w") as fh:
            fh.write("# hi\n")
        bare = tmp_path / "remote.git"                   # the "provisioned" remote
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)

        w.hub._viewer = _inert_hub_client()   # pretend connected
        pushed = []
        w.hub.publish_project = lambda rec: pushed.append(rec)
        w._share_project(local.id)
        _wait_tasks(w, qapp)                               # commit runs off the GUI thread
        assert local.id in w._pending_share                # queued to push
        assert local.id not in w._project_mgr._by_id       # local untracked (now ☁)

        # the hub provisions the repo + echoes the record back with the git_remote
        rec2 = dict(pushed[-1])
        rec2["git_remote"] = _alias_remote(monkeypatch, bare)
        w._project_mgr.apply_hub_record(rec2)
        w._on_hub_projects_changed()                       # → push the queued content
        _wait_tasks(w, qapp)                                # push runs in the background

        assert local.id not in w._pending_share            # pushed + cleared
        files = subprocess.run(["git", "-C", str(bare), "ls-tree", "-r", "--name-only", "HEAD"],
                               capture_output=True, text=True).stdout
        assert "notes.md" in files and "project.json" in files   # the content reached the repo
    finally:
        w.close()


@pytest.mark.ui
def test_clone_hub_project(qapp, tmp_path, monkeypatch, make_window):
    """Clone-from-hub: a hub project carrying a git URL → clone its repo to a local
    working copy, tracked + active, with the hub cache entry deduped away."""
    import subprocess
    from qtpy.QtWidgets import QFileDialog
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.core.projects import Project
    w = make_window()
    try:
        src = Project.create(str(tmp_path / "src"), "Shared")    # a real project repo
        sid = src.id
        rs = ProjectRepo(str(tmp_path / "src"))
        rs.commit("init")
        bare = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        rs.set_remote(str(bare))
        assert rs.push()[0]
        # a hub record (same id) pointing at the shared repo (by a network URL)
        w._project_mgr.apply_hub_record(
            {"id": sid, "name": "Shared", "version": 1, "sources": [], "windows": [],
             "layouts": {}, "deleted": False,
             "git_remote": _alias_remote(monkeypatch, bare)})
        # clone it (the folder picker is monkeypatched to a temp parent)
        parent = tmp_path / "checkouts"
        parent.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                            staticmethod(lambda *a, **k: str(parent)))
        w._clone_hub_project(sid)
        _wait_tasks(w, qapp)                                      # clone runs in the background
        dest = parent / "Shared"
        assert (dest / "project.json").exists()                  # cloned working copy
        assert w._project_mgr.active is not None and not w._project_mgr.active.is_hub
        shared = [p for p in w._project_mgr.projects() if p.name == "Shared"]
        assert len(shared) == 1 and not shared[0].is_hub         # deduped to the local copy
    finally:
        w.close()


@pytest.mark.ui
def test_git_identity_attributes_commits(qapp, make_window):
    """A configured git identity attributes project commits to the real user."""
    import os
    import subprocess
    from ferrodac.ui._common import app_settings
    w = make_window()
    s = app_settings()
    try:
        s.setValue("git/name", "Grace Hopper")
        s.setValue("git/email", "grace@navy.mil")
        assert w._git_identity() == ("Grace Hopper", "grace@navy.mil")
        p = w._project_mgr.active
        with open(os.path.join(p.path, "note.md"), "w") as fh:
            fh.write("hi\n")
        w._commit_project("identity test")
        _wait_tasks(w, qapp)                             # commit runs off the GUI thread
        out = subprocess.run(["git", "-C", p.path, "log", "-1", "--format=%an|%ae"],
                             capture_output=True, text=True).stdout.strip()
        assert out == "Grace Hopper|grace@navy.mil"
    finally:
        s.remove("git/name")
        s.remove("git/email")
        w.close()


@pytest.mark.ui
def test_history_dialog_remote_push(qapp, tmp_path):
    """The History dialog shows the remote and pushes to it (offline, a local bare)."""
    import os
    import subprocess
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    proj = tmp_path / "p"
    proj.mkdir()
    repo = ProjectRepo(str(proj))
    with open(os.path.join(proj, "a.txt"), "w") as fh:
        fh.write("x\n")
    repo.commit("init")
    repo.set_remote(str(bare))
    dlg = HistoryDialog(repo, "P", None)
    try:
        assert str(bare) in dlg._remote_lbl.text()
        dlg._push()
        assert "✔" in dlg._result.text(), dlg._result.text()
        out = subprocess.run(["git", "-C", str(bare), "log", "--oneline"],
                             capture_output=True, text=True)
        assert "init" in out.stdout                        # the remote received the commit
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_restore_reenables_painting_even_on_error(qapp, make_window):
    """The startup restore freezes painting (no default-layout-then-reassemble flash, #9)
    and MUST re-enable it — even if open_session throws — or the window stays blank."""
    w = make_window()
    try:
        w.setUpdatesEnabled(False)                       # as _init_session_persistence does
        def boom(*_a):
            raise RuntimeError("bad layout")
        w.open_session = boom
        w._restore_and_enable_autosave()                 # must not leave painting frozen
        assert w.updatesEnabled() is True
    finally:
        w.close()


@pytest.mark.ui
def test_sources_rebuild_leaves_painting_enabled(qapp, make_window):
    """A ports_changed rebuild freezes painting during the clear→refill (#9) but always
    restores it."""
    w = make_window()
    try:
        sp = w.sources_panel
        sp._rebuild()
        assert sp.updatesEnabled() is True
    finally:
        w.close()


@pytest.mark.ui
def test_route_to_chart_backfills_recorded_history(qapp, make_window):
    """Routing a source onto a chart replays its recorded history for the current
    window — the chart shows existing data, not just live from the click moment (#8).
    Fed directly to that panel, so it happens even with nothing streaming live."""
    import time as _time

    import numpy as np
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        db = w.dashboard
        # recorded history for a channel with no live device, an hour back
        base = _time.time() - 3600.0
        st = w.store_writer.store
        st.add_source("dev/temp")
        ts = base + np.arange(200) * 0.1
        st.append("dev/temp", ts, 20.0 + np.sin(ts), epoch="e0")
        st.finalize_rollups("dev/temp")
        # a window that covers the history (grow from before it)
        w.time_context.anchor = base - 1.0
        w.time_context.grow = True
        db._sources["dev/temp"] = SourcePort(
            "dev/temp", "Temperature", "float", "°C", "dev", "device")

        pid = db.add_panel("chart")
        panel = db.panel(pid)
        assert "dev/temp" not in panel._buf              # nothing shown yet
        db.set_route("dev/temp", pid, True)              # route → backfill fires
        assert "dev/temp" in panel._buf
        # the backfill read rides ReadService (off the GUI thread) and lands async
        assert _process_until(qapp, lambda: len(panel._buf["dev/temp"]) > 0)
        # backfilled from a bounded downsampled query (display-res, not full-res raw):
        # 200 samples < budget → all returned, but never more than the point budget
        n = len(panel._buf["dev/temp"])
        assert 0 < n <= 200                              # the recorded window, display-bounded
    finally:
        w.close()


# -- recording plot export (ui-charts-2) -------------------------------------------

def _recording_with_chart(w, now):
    """3000 samples of dev/a over [now-4000, now-3700] in the window's store, routed
    onto the dashboard's chart, and a finished RECORDING over that span. Returns the
    chart's panel id and the recording's id."""
    from ferrodac.core.tag import RECORDING
    from ferrodac.ui.workspace import SourcePort
    db = w.dashboard
    st = w.store_writer.store
    st.add_source("dev/a")
    ts = now - 4000.0 + np.arange(3000) * 0.1
    st.append("dev/a", ts, 1.0 + np.sin(ts) ** 2, epoch="e0")
    st.finalize_rollups("dev/a")
    db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "", "dev", "device")
    pid = db.default_sink_id or db.add_panel("chart")
    db.set_route("dev/a", pid, True)
    rid = db.markers.add(now - 4000.0, kind=RECORDING, label="REC")
    db.markers.update(rid, t_end=now - 3700.0)
    return pid, rid


def _spy_exporter(monkeypatch):
    """Patch ImageExporter.export: record, per call, the most points any curve of the
    exported plot holds at that moment, and write a stub file (so the export counts)."""
    from pyqtgraph.exporters import ImageExporter
    calls = []

    def export(self, fileName=None, toBytes=False, copy=False):
        n = 0
        for item in self.item.listDataItems():
            x = item.getData()[0]
            n = max(n, 0 if x is None else len(x))
        calls.append(n)
        with open(fileName, "wb") as fh:
            fh.write(b"png")
    monkeypatch.setattr(ImageExporter, "export", export)
    return calls


@pytest.mark.ui
def test_recording_plot_export_waits_for_chart_data(qapp, make_window, monkeypatch,
                                                     tmp_path):
    """ui-charts-2: the recording plot export (Events 'Plots', doc /rec Export now)
    exported right after ONE processEvents(), before the window query and the
    re-stream had landed, so every chart came out blank. It now waits until the
    charts hold their data. It renders off-screen from a PRIVATE TimeContext, so the
    shared timeline is never parked and never needs restoring (CG-4 x UC-2, A5)."""
    import time as _time
    calls = _spy_exporter(monkeypatch)
    w = make_window()
    try:
        tc = w.time_context
        nav0 = tc.nav
        _, rid = _recording_with_chart(w, _time.time())
        got = []
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert _process_until(qapp, lambda: got, 15.0)
        assert calls and calls[0] > 100              # the curve was drawn (0 before)
        assert len(got[0]) == 1 and got[0][0]["kind"] == "plot"
        assert tc.following and tc.nav == nav0       # the shared timeline never moved
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_never_pauses_live_control(qapp, make_window, monkeypatch,
                                                         tmp_path):
    """CG-4 x UC-2 (A5): CG-4 pauses processor-derived control whenever the shared
    timeline is not live, so the export must not park it. While the export waits for
    its data the dashboard still reads as live; the user's own navigation meanwhile
    neither cancels the export nor is undone by it."""
    import time as _time
    from ferrodac.ui.chartfeed import ChartFeed
    calls = _spy_exporter(monkeypatch)
    hold = [True]
    real = ChartFeed.draws_pending
    monkeypatch.setattr(ChartFeed, "draws_pending",
                        lambda self: 1 if hold[0] else real(self))
    w = make_window()
    try:
        tc = w.time_context
        now = _time.time()
        _, rid = _recording_with_chart(w, now)
        got = []
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        _process_until(qapp, lambda: False, 0.3)      # the export is waiting
        assert not got
        assert tc.following and w.dashboard._is_live()   # derived control stays live
        tc.park(now - 100.0)                          # the user navigates meanwhile
        hold[0] = False
        assert _process_until(qapp, lambda: got, 15.0)
        assert len(got[0]) == 1 and calls[0] > 100    # not cancelled; data drawn
        assert not tc.following                       # the user's view is kept
        assert tc.head == pytest.approx(now - 100.0, abs=1.0)
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_times_out_but_exports(qapp, make_window, monkeypatch,
                                                     tmp_path):
    """Data still loading after timeout_s: the plots are exported anyway and the
    status says they may be incomplete. A second export while one runs waits its
    turn in the render FIFO (DESIGN §18.4: recordings and procedure plots share
    one queue) and the status bar says it is queued; it runs once the first is
    done."""
    import time as _time
    from ferrodac.ui.chartfeed import ChartFeed
    calls = _spy_exporter(monkeypatch)
    monkeypatch.setattr(ChartFeed, "draws_pending", lambda self: 1)
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        got, again = [], []
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append, timeout_s=0.2)
        w._render_recording_plots(rid, str(tmp_path), on_done=again.append,
                                  timeout_s=0.2)
        assert again == []                            # queued, not refused
        assert "queued" in w.statusBar().currentMessage()
        assert _process_until(qapp, lambda: got and again, 10.0)
        assert calls and len(got[0]) == 1             # exported anyway
        assert len(again[0]) == 1                     # …and then the queued one
        assert "incomplete" in w.statusBar().currentMessage()
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_fails_loudly_on_hub_data_it_could_not_read(
        qapp, make_window, monkeypatch, tmp_path):
    """DESIGN §22 I-16: a window read that could not serve a span (a hub Query that
    failed, a hub coverage not known) still failed after its retries — the plot
    export writes NO plot and says which curve and which span it could not read,
    instead of writing a plot that silently misses that data (before: the PNG was
    written, the failure shown nowhere). A read that heals on a retry exports."""
    import time as _time
    import ferrodac.ui.chartfeed as chartfeed
    calls = _spy_exporter(monkeypatch)
    monkeypatch.setattr(chartfeed, "_RETRY_MS", (10, 10, 10))
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        real = w.resolver.query_display
        flaky = {"left": 10**6}

        def hub_gone(series, t0, t1, max_points=2000, local_only=False, bracket=False):
            x, y, failed = real(series, t0, t1, max_points, local_only, bracket)
            if flaky["left"] > 0:
                flaky["left"] -= 1
                return x[:0], y[:0], [(float(t0), float(t1))]
            return x, y, failed
        monkeypatch.setattr(w.resolver, "query_display", hub_gone)
        got = []
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert _process_until(qapp, lambda: got, 15.0)
        msg = w.statusBar().currentMessage()
        assert got == [[]] and calls == []             # no plot written
        assert "could not read" in msg and "dev/a" in msg and "no plot was written" in msg
        flaky["left"] = 1                              # one failure, healed on retry #1
        again = []
        w._render_recording_plots(rid, str(tmp_path), on_done=again.append)
        assert _process_until(qapp, lambda: again, 15.0)
        assert len(again[0]) == 1 and calls and calls[0] > 100
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_writes_no_plot_while_a_chart_read_never_landed(
        qapp, make_window, monkeypatch, tmp_path):
    """DESIGN §22 I-16: the deadline passed with a stored curve's window read still
    in flight (a hub that neither answers nor fails): the plot used to be written
    anyway, "may be incomplete" in the status bar for 10 s — for a procedure's
    ctx.plot nothing at all. No plot now; the status bar names the curve."""
    import time as _time
    calls = _spy_exporter(monkeypatch)
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        held = []

        def never(series, t0, t1, max_points=2000, *, key=None, on_result=None,
                  on_error=None, bracket=False):
            held.append(series)                    # the read never answers
            return None
        monkeypatch.setattr(w.reads, "query_display", never)
        got = []
        job = w._render_recording_plots(rid, str(tmp_path), on_done=got.append,
                                        timeout_s=0.5)
        assert _process_until(qapp, lambda: got, 10.0)
        msg = w.statusBar().currentMessage()
        assert held and got == [[]] and calls == []
        assert "(dev/a) still loading after 0.5 s, so no plot was written" in msg, msg
        assert job["error"] and "dev/a" in job["error"]
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_fails_on_a_processor_input_the_hub_did_not_deliver(
        qapp, make_window, monkeypatch, tmp_path):
    """A chart of a processor's output whose input only the hub holds: the export's
    private re-stream read it with the non-strict read, which takes a failed hub
    read for "no data" — the computed curve came out with a hole, the plot written,
    the badge and the status bar silent. The re-stream now reads it strictly: the
    export writes no plot and names the computed curve and its input."""
    import time as _time
    from ferrodac.analysis import PROCESSOR_TYPES
    from ferrodac.analysis.processor import Port, Processor
    from ferrodac.net.readtier import HubReadError
    from ferrodac.ui.workspace import SourcePort

    class _Double(Processor):
        kind = "cc_double"
        label = "Double"
        accepts = "float"
        id_prefix = "ccdbl"
        requires_gui = True

        def outputs(self):
            return [Port(f"ccdbl/{self.id}", "doubled", "float", "")]

        def process(self, value):
            return {f"ccdbl/{self.id}": 2.0 * float(value)}

    class Hub:                                        # holds hub/x; ReadRaw fails
        def coverage(self, series):
            return [(now - 4000.0, now - 3700.0)] if series == "hub/x" else []

        def coverage_strict(self, series):
            return self.coverage(series)

        def cached_coverage(self, series):
            return self.coverage(series)

        def query(self, series, t0, t1, max_points=2000):
            return np.array([]), np.array([])

        def read_raw(self, series, t0, t1):
            return np.array([]), np.array([])

        def read_raw_bulk(self, series, t0, t1):
            raise HubReadError(f"hub read of {series}: DEADLINE_EXCEEDED",
                               series=series, span=(t0, t1))

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    calls = _spy_exporter(monkeypatch)
    now = _time.time()
    w = make_window()
    try:
        db = w.dashboard
        _, rid = _recording_with_chart(w, now)
        w.resolver.set_remote(Hub())
        db._sources["hub/x"] = SourcePort("hub/x", "X", "float", "", "hub", "device")
        proc = db.add_processor(_Double.kind, "hub/x")
        derived = db.add_panel("chart")
        db.set_route(f"ccdbl/{proc}", derived, True)
        got = []
        job = w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert _process_until(qapp, lambda: got, 15.0)
        msg = w.statusBar().currentMessage()
        assert got == [[]] and calls == [], msg
        assert "(computed from hub/x)" in msg and "no plot was written" in msg, msg
        assert "computed from hub/x" in job["error"]
    finally:
        w.resolver.clear_remote()
        w.close()


@pytest.mark.ui
def test_a_failed_file_export_is_shown_in_a_box_not_only_the_status_bar(
        qapp, make_window, monkeypatch, tmp_path):
    """File ▸ Export that stops (hub data it should hold not read, §22 I-16): the
    reason went to an 8 s status line that a long message ran off the window's edge.
    Now a box says it, the readable sentence first, and nothing is left behind."""
    from qtpy.QtWidgets import QFileDialog
    from ferrodac.store.exportcheck import ExportIncomplete
    _fake_doc_export(monkeypatch, error=ExportIncomplete(
        "Foreline (hub/f) could not be read from the hub for 2026-12-16 09:39:00 – "
        "09:48:00, so nothing was written. Try again when the hub answers."))
    folder = tmp_path / "exports"
    folder.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: str(folder)))
    import os
    import time as _time
    w = make_window()
    try:
        _recording_with_chart(w, _time.time())         # a source to export
        w._on_export()
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: getattr(w, "_export_failure_box", None)
                              is not None, 5.0)
        box = w._export_failure_box
        assert box.isVisible() and not box.isModal()
        assert box.text().startswith("Export failed: Foreline (hub/f) could not be read")
        assert w.statusBar().currentMessage() == box.text()
        assert os.listdir(folder) == []            # no half-written bundle
        box.close()
    finally:
        w.close()


@pytest.mark.ui
def test_doc_export_shows_both_failures_when_csv_and_plots_fail(qapp, make_window,
                                                                monkeypatch):
    """doc /rec Export now with the hub down: the CSV export and the plot render both
    fail. The render's message used to replace the CSV's at once (the CSV failure,
    which names the channel and span, reached only the log). Both are shown now."""
    import time as _time
    from qtpy.QtCore import QTimer
    from ferrodac.store.exportcheck import ExportIncomplete
    _fake_doc_export(monkeypatch, error=ExportIncomplete(
        "Foreline (hub/f) could not be read from the hub for 09:39 – 09:48"))
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())

        def render(rec_id, dest_dir, spec=None, on_done=None, timeout_s=60.0):
            job = {"error": "could not read A (dev/a) from the hub"}

            def fire():                            # as _start_offscreen.finish does
                try:
                    on_done([])
                finally:
                    w.statusBar().showMessage(f"Recording plots failed: {job['error']}")
            QTimer.singleShot(0, fire)
            return job
        monkeypatch.setattr(w, "_render_recording_plots", render)
        got = []
        w._export_recording_for_doc(rid, got.append)
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: got and "Export failed"
                              in w.statusBar().currentMessage(), 5.0)
        msg = w.statusBar().currentMessage()
        assert "Foreline (hub/f) could not be read" in msg
        assert "Recording plots failed: could not read A (dev/a)" in msg
    finally:
        w.close()


class _HubDown:
    """A hub tier that is attached but unreachable (helios rebooting): GetCoverage
    fails (coverage_strict raises), nothing cached; `down = False`: it answers, holding
    nothing."""

    down = True

    def coverage(self, series):
        return []

    def coverage_strict(self, series):
        from ferrodac.net.readtier import HubReadError
        if self.down:
            raise HubReadError(f"hub coverage of {series}: UNAVAILABLE")
        return []

    def cached_coverage(self, series):
        return []

    def query(self, *a, **k):
        return np.array([]), np.array([])

    def read_raw(self, *a, **k):
        return np.array([]), np.array([])


def _bench_with_own_data(w, now):
    """This PC's own Chamber gauge (dev/x) and RGA (rga/spec) stored over the last
    30 s, on the dashboard as its devices."""
    from ferrodac.ui.workspace import SourcePort
    db = w.dashboard
    st = w.store_writer.store
    st.add_source("dev/x", name="Chamber", unit="mbar")
    t = now - 30.0 + np.arange(30.0)
    st.append("dev/x", t, np.ones_like(t), epoch="e0")
    st.finalize_rollups("dev/x")
    db._sources["dev/x"] = SourcePort("dev/x", "Chamber", "float", "mbar", "Bench 1",
                                      "device")
    st.add_source("rga/spec", name="RGA", unit="A", dtype="trace")
    st.append_traces("rga/spec", [now - 20.0, now - 10.0], np.arange(1.0, 51.0),
                     np.ones((2, 50)), epoch="e0")
    db._sources["rga/spec"] = SourcePort("rga/spec", "RGA", "trace", "A", "Bench 1",
                                         "device")


def _record(w, qapp, t0, t1):
    """Record → Stop over [t0, t1] and wait for the export at Stop; the card."""
    rec = w._recording
    rec._now = lambda: t0
    assert rec.toggle() == "started"
    rec._now = lambda: t1
    assert rec.toggle() == "stopped"
    _wait_tasks(w, qapp)
    for _ in range(20):
        qapp.processEvents()
    return w.dashboard.markers.get(rec.last_closed_mid)


@pytest.mark.ui
def test_stop_saves_a_bench_s_own_channels_while_the_hub_is_down(qapp, make_window):
    """Record → Stop on a bench whose own channels are all stored here, the hub
    attached but unreachable (helios rebooting, 2026-12-08): the export at Stop
    stopped ("only the hub holds it") for a trend cursor's output on a chart —
    stored nowhere, no hub ever holds it — and for each channel of the cached hub
    catalog (other benches', nothing here shows them): no bundle, "export failed" on
    the card, ⬇ CSV and File ▸ Export failing too until the hub was back. The
    bundle is written now; what could not be checked is listed as warnings."""
    import json
    import os
    import time as _time
    w = make_window()
    try:
        db = w.dashboard
        now = _time.time()
        w.hub._hub_sources = [("bench2/foreline", "Foreline", "mbar", "scalar")]
        db.refresh_ports()                           # the connect-time catalog landed
        _bench_with_own_data(w, now)
        db.add_processor("cursor", "rga/spec", mz=28.0)
        cur = next(k for k in db.export_sources() if k.startswith("cur/"))
        db.set_route(cur, db.add_panel("chart"), True)   # the trend, on a chart
        assert "bench2/foreline" in db.export_sources()
        w.resolver.set_remote(_HubDown())
        m = _record(w, qapp, now - 30.0, now)
        assert m.run_dir and os.path.isfile(os.path.join(m.run_dir, "data.csv")), \
            m.comment
        assert m.comment.endswith(" sources"), m.comment
        with open(os.path.join(m.run_dir, "manifest.json"), encoding="utf-8") as fh:
            man = json.load(fh)
        assert {s["key"] for s in man["sources"]} >= {"dev/x", "rga/spec"}
        warned = {x.split(":")[0] for x in man["warnings"]}
        assert {cur, "bench2/foreline"} <= warned, man["warnings"]
    finally:
        w.resolver.clear_remote()
        w.close()


@pytest.mark.ui
def test_a_card_whose_export_at_stop_failed_saves_it_to_the_project_again(
        qapp, make_window, monkeypatch):
    """The export at Stop failed (a colleague's channel on a chart, the hub down):
    the card said to use ⬇ CSV, which wrote to a folder the user picks — never the
    project's run folder (no run_dir: the /rec macro and the collaborators got
    nothing) — and then reset the comment as if Stop had saved it; the doc Export
    now, which does write the run folder, left "export failed" standing. Now ⬇ CSV
    saves it into the project as Stop would have, and either export clears it."""
    import os
    import time as _time
    from qtpy.QtWidgets import QFileDialog
    from ferrodac.core.recording import EXPORT_FAILED_COMMENT
    from ferrodac.ui.workspace import SourcePort
    picked = []
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: picked.append(1) or ""))
    w = make_window()
    try:
        db = w.dashboard
        now = _time.time()
        _bench_with_own_data(w, now)
        db._sources["hub/f"] = SourcePort("hub/f", "Foreline", "float", "mbar",
                                          "Bench 2", "remote")
        db.set_route("hub/f", db.add_panel("chart"), True)   # a colleague's gauge
        hub = _HubDown()
        w.resolver.set_remote(hub)
        m = _record(w, qapp, now - 30.0, now)
        assert m.comment == EXPORT_FAILED_COMMENT and not m.run_dir
        hub.down = False                             # the hub is back
        w._export_recording_csv(m.id)
        _wait_tasks(w, qapp)
        for _ in range(20):
            qapp.processEvents()
        m = db.markers.get(m.id)
        assert picked == []                          # no folder asked for
        assert m.run_dir and os.path.dirname(m.run_dir) == os.path.normpath(
            w._runs_dir()), m.run_dir
        assert os.path.isfile(os.path.join(m.run_dir, "data.csv"))
        assert m.comment == "2 sources", m.comment
        # the doc /rec Export now writes the run folder too: it clears it as well
        db.markers.update(m.id, comment=EXPORT_FAILED_COMMENT)
        monkeypatch.setattr(w, "_render_recording_plots",
                            lambda rid, d, spec=None, on_done=None, timeout_s=60.0:
                            on_done([]))
        got = []
        w._export_recording_for_doc(m.id, got.append)
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: got, 5.0)
        assert db.markers.get(m.id).comment == "2 sources"
    finally:
        w.resolver.clear_remote()
        w.close()


@pytest.mark.ui
@pytest.mark.parametrize("kind", ["waterfall", "specwf", "spectrum"])
def test_recording_plot_export_fails_on_a_hub_trace_it_could_not_read(
        qapp, make_window, monkeypatch, tmp_path, kind):
    """A waterfall or spectrum of a colleague's RGA (a trace only the hub holds): the
    private re-stream recorded the failed hub read, but only processor curves were
    checked against it — the waterfall PNG was written empty, a specwf left out, no
    error, no word. Now no plot is written and the message names the RGA."""
    import time as _time
    from ferrodac.net.readtier import HubReadError
    from ferrodac.ui.workspace import SourcePort
    now = _time.time()

    class Hub:
        def coverage(self, series):
            return [(now - 4000.0, now - 3700.0)] if series == "hub/spec" else []
        coverage_strict = coverage
        cached_coverage = coverage

        def source_dtype(self, series):
            return "trace" if series == "hub/spec" else "scalar"

        def query(self, series, t0, t1, max_points=2000):
            return np.array([]), np.array([])

        def read_raw(self, series, t0, t1):
            return np.array([]), np.array([])

        def read_raw_trace(self, series, t0, t1):
            return []

        def read_raw_trace_bulk(self, series, t0, t1):
            raise HubReadError(f"hub trace read of {series}: DEADLINE_EXCEEDED",
                               series=series, span=(t0, t1))

    calls = _spy_exporter(monkeypatch)
    w = make_window()
    try:
        db = w.dashboard
        _, rid = _recording_with_chart(w, now)
        w.resolver.set_remote(Hub())
        db._sources["hub/spec"] = SourcePort("hub/spec", "RGA", "trace", "A", "Bench 2",
                                             "remote")
        db.set_route("hub/spec", db.add_panel(kind), True)
        got = []
        job = w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert _process_until(qapp, lambda: got, 20.0)
        msg = w.statusBar().currentMessage()
        assert got == [[]] and calls == [], (got, msg)
        assert "RGA · Bench 2 (hub/spec)" in job["error"], job["error"]
        assert "no plot was written" in msg, msg
    finally:
        w.resolver.clear_remote()
        w.close()


@pytest.mark.ui
def test_recording_plot_export_fails_on_a_processor_input_a_hung_hub_still_reads(
        qapp, make_window, monkeypatch, tmp_path):
    """The processor-input check on a HUNG hub: the strict re-stream read of the
    input sat on its (bulk) deadlines past the plot export's, and at the deadline
    only the stored curves counted as loading — the plot was written with the
    computed curve empty and a "may be incomplete" line (helios froze, 2026-12-08).
    A curve whose hub-only input the re-stream has not read yet is still loading
    now: no plot, and the message names it and the hub."""
    import time as _time
    from ferrodac.analysis import PROCESSOR_TYPES
    from ferrodac.analysis.processor import Port, Processor
    from ferrodac.net.readtier import HubReadError
    from ferrodac.ui.workspace import SourcePort
    hang = 1.5

    class _Double(Processor):
        kind = "cc_hung_double"
        label = "Double"
        accepts = "float"
        id_prefix = "cchd"
        requires_gui = True

        def outputs(self):
            return [Port(f"cchd/{self.id}", "doubled", "float", "")]

        def process(self, value):
            return {f"cchd/{self.id}": 2.0 * float(value)}

    class Hub:                                        # holds hub/x; every RPC hangs
        def coverage(self, series):
            return [(now - 4000.0, now - 3700.0)] if series == "hub/x" else []

        def coverage_strict(self, series):
            _time.sleep(hang)
            raise HubReadError(f"hub coverage of {series}: DEADLINE_EXCEEDED",
                               series=series)

        def cached_coverage(self, series):
            return self.coverage(series)

        def query(self, series, t0, t1, max_points=2000):
            return np.array([]), np.array([])

        def read_raw(self, series, t0, t1):
            return np.array([]), np.array([])

        def read_raw_bulk(self, series, t0, t1):
            _time.sleep(hang)
            raise HubReadError(f"hub read of {series}: DEADLINE_EXCEEDED",
                               series=series, span=(t0, t1))

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    calls = _spy_exporter(monkeypatch)
    now = _time.time()
    w = make_window()
    try:
        db = w.dashboard
        _, rid = _recording_with_chart(w, now)
        w.resolver.set_remote(Hub())
        db._sources["hub/x"] = SourcePort("hub/x", "X", "float", "", "hub", "remote")
        proc = db.add_processor(_Double.kind, "hub/x")
        db.set_route(f"cchd/{proc}", db.add_panel("chart"), True)
        got = []
        job = w._render_recording_plots(rid, str(tmp_path), on_done=got.append,
                                        timeout_s=0.5)
        assert _process_until(qapp, lambda: got, 10.0)
        msg = w.statusBar().currentMessage()
        assert got == [[]] and calls == [], (got, msg)
        assert "doubled (computed from hub/x) still loading after 0.5 s" in job["error"]
        assert "Try again when the hub answers" in job["error"]
    finally:
        w.resolver.clear_remote()
        _process_until(qapp, lambda: False, 2 * hang + 0.5)   # the hung worker ends
        w.close()


@pytest.mark.ui
def test_recording_plot_export_answered_when_window_closes(qapp, make_window,
                                                            monkeypatch, tmp_path):
    """Closing the window while an export waits for its data stops it, deletes its
    off-screen copies and answers its caller with no files (no exporter call)."""
    import time as _time
    from ferrodac.ui.chartfeed import ChartFeed
    calls = _spy_exporter(monkeypatch)
    monkeypatch.setattr(ChartFeed, "draws_pending", lambda self: 1)
    w = make_window()
    got = []
    try:
        _, rid = _recording_with_chart(w, _time.time())
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert w._plot_render is not None and got == []
    finally:
        w.close()
    assert got == [[]] and calls == []
    assert w._plot_render is None


@pytest.mark.ui
def test_recording_export_callers_complete_async(qapp, make_window, monkeypatch):
    """Both callers of the now-asynchronous render finish in its callback: the doc
    /rec Export now hands the CSV + plots to on_done, and the Events 'Plots' button
    reports the exported plots."""
    import time as _time
    from qtpy.QtWidgets import QFileDialog
    _spy_exporter(monkeypatch)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: ""))
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        got = []
        w._export_recording_for_doc(rid, got.append)
        assert _process_until(qapp, lambda: got, 15.0)
        kinds = sorted(f["kind"] for f in got[0])
        assert kinds == ["csv", "plot"], got
        w._export_plots(rid)
        assert _process_until(
            qapp, lambda: "Exported 1 plot" in w.statusBar().currentMessage(), 15.0)
    finally:
        w.close()


# -- doc /rec Export now (ui-charts-12) --------------------------------------------

def _fake_doc_export(monkeypatch, *, delay=0.0, error=None):
    """Replace ferrodac.store.export_window with a fake that records the thread it
    ran on, sleeps `delay`, then raises `error` or writes data.csv and returns a
    manifest. Returns the list of threads it ran on."""
    import os
    import threading
    import time as _time
    import ferrodac.store as store_mod
    threads = []

    def fake(dest, sources, reader, t0, t1, fill=False, tags=None, store=None,
             media_root=None):
        threads.append(threading.current_thread())
        _time.sleep(delay)
        if error is not None:
            raise error
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "data.csv"), "w") as fh:
            fh.write("t\n")
        return {"sources": []}
    monkeypatch.setattr(store_mod, "export_window", fake)
    return threads


def _stub_plot_render(monkeypatch, w):
    """Stand in for the off-screen plot render: answer at once with no plots."""
    calls = []

    def render(rec_id, dest_dir, spec=None, on_done=None, timeout_s=60.0):
        calls.append(rec_id)
        on_done([])
    monkeypatch.setattr(w, "_render_recording_plots", render)
    return calls


@pytest.mark.ui
def test_doc_export_runs_off_gui_thread(qapp, make_window, monkeypatch):
    """ui-charts-12: the doc /rec Export now ran export_window INLINE on the GUI
    thread (1-1.5 s for 1 h x 10 sources, 37 s for 24 h). It now runs as a task:
    the call returns at once and on_done still gets the CSV, then the plots."""
    import threading
    import time as _time
    threads = _fake_doc_export(monkeypatch, delay=0.2)
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        renders = _stub_plot_render(monkeypatch, w)
        got = []
        t0 = _time.perf_counter()
        w._export_recording_for_doc(rid, got.append)
        assert _time.perf_counter() - t0 < 0.05        # the GUI thread is not held
        assert got == []
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: got, 5.0)
        assert threads and threads[0] is not threading.main_thread()
        assert [f["kind"] for f in got[0]] == ["csv"]
        assert got[0][0]["name"] == "data.csv"
        assert renders == [rid]                         # the plots render after it
    finally:
        w.close()


@pytest.mark.ui
def test_doc_export_failure_is_surfaced(qapp, make_window, monkeypatch):
    """A failed CSV export was swallowed (`except Exception: pass`). It is now shown
    in the status bar, and on_done is still answered (with the plots)."""
    import time as _time
    _fake_doc_export(monkeypatch, error=RuntimeError("disk full"))
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        renders = _stub_plot_render(monkeypatch, w)
        got = []
        w._export_recording_for_doc(rid, got.append)
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: got, 5.0)
        assert got == [[]]                              # answered: no CSV, no plots
        assert renders == [rid]                         # the plots still render
        msg = w.statusBar().currentMessage()
        assert msg.startswith("Export failed"), msg
        assert "disk full" in msg
    finally:
        w.close()


@pytest.mark.ui
def test_doc_export_flushes_writer(qapp, make_window, monkeypatch):
    """Export now drains the store writer's pending buffer first, on the worker (as
    Stop-Recording does), so the newest samples of the span are in the CSV."""
    import threading
    import time as _time
    threads = _fake_doc_export(monkeypatch)
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        _stub_plot_render(monkeypatch, w)
        flushed = []
        real = w.store_writer.flush_all

        def spy():
            flushed.append(threading.current_thread())
            return real()
        monkeypatch.setattr(w.store_writer, "flush_all", spy)
        got = []
        w._export_recording_for_doc(rid, got.append)
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: got, 5.0)
        assert len(flushed) == 1
        assert flushed[0] is not threading.main_thread()
        assert threads == flushed                       # flushed on the export's worker
    finally:
        w.close()


@pytest.mark.ui
def test_doc_export_second_request_is_refused(qapp, make_window, monkeypatch):
    """A second Export now of the same recording while the first runs is refused at
    once: on_done([]) and the status bar says why. The first one still completes."""
    import time as _time
    _fake_doc_export(monkeypatch, delay=0.3)
    w = make_window()
    try:
        _, rid = _recording_with_chart(w, _time.time())
        _stub_plot_render(monkeypatch, w)
        first, second = [], []
        w._export_recording_for_doc(rid, first.append)
        w._export_recording_for_doc(rid, second.append)
        assert second == [[]]
        assert "already being exported" in w.statusBar().currentMessage()
        _wait_tasks(w, qapp)
        assert _process_until(qapp, lambda: first, 5.0)
        assert [f["kind"] for f in first[0]] == ["csv"]
    finally:
        w.close()


@pytest.mark.ui
def test_recording_plot_export_restreams_through_private_processors(
        qapp, make_window, monkeypatch, tmp_path):
    """The export's PRIVATE re-stream: a processor bound to the stored dev/a, its
    derived output routed to a second chart, and a stored trace source routed to a
    waterfall. At export time the derived chart copy holds the processor copy's
    output, the waterfall copy holds the stored scans, the private replay has
    finished loading, the LIVE processor never saw the replayed history (only its
    copy ran: Dashboard.processor_copies / offscreen_copy, OffscreenPlotRender.
    _run_processors), and the shared timeline kept following. The history read is
    slowed so the window draws land well before the re-stream: the export must
    wait for the private replay's `loading`, not just for the draws."""
    import time as _time
    from pyqtgraph.exporters import ImageExporter
    from ferrodac.analysis import PROCESSOR_TYPES
    from ferrodac.analysis.processor import Port, Processor
    from ferrodac.store.replay import PlaybackSource
    from ferrodac.ui.workspace import SourcePort

    ran = []                                          # the instance of each process()

    class _Double(Processor):
        kind = "uc2_double"
        label = "Double"
        accepts = "float"
        id_prefix = "uc2dbl"
        requires_gui = True

        def outputs(self):
            return [Port(f"uc2dbl/{self.id}", "out", "float", "")]

        def process(self, value):
            ran.append(self)
            return {f"uc2dbl/{self.id}": 2.0 * float(value)}

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    stream = PlaybackSource.stream

    def slow_stream(self, *a, **kw):                  # worker thread: a slow read
        _time.sleep(0.3)
        return stream(self, *a, **kw)

    monkeypatch.setattr(PlaybackSource, "stream", slow_stream)
    w = make_window()
    try:
        db, tc = w.dashboard, w.time_context
        nav0 = tc.nav
        now = _time.time()
        _, rid = _recording_with_chart(w, now)
        st = w.store_writer.store
        st.add_source("rga/spec", dtype="trace")
        n_scans = 40
        st.append_traces("rga/spec", now - 3990.0 + np.arange(n_scans) * 5.0,
                         np.arange(16.0), 1.0 + np.ones((n_scans, 16)), epoch="t0")
        db._sources["rga/spec"] = SourcePort("rga/spec", "spec", "trace", "", "rga",
                                             "device")
        wf = db.add_panel("waterfall")
        db.set_route("rga/spec", wf, True)
        proc = db.add_processor(_Double.kind, "dev/a")
        live = db.processor(proc)
        derived = db.add_panel("chart")
        db.set_route(f"uc2dbl/{proc}", derived, True)

        copies = {}                                   # export item -> (panel id, copy)
        at = {}                                       # panel id -> state at its export
        loading = []
        real = w._export_offscreen_plots

        def export_plots(job, dest_dir, spec=None):
            loading.append(job.replay.loading)
            for orig, cp in job.copies:
                copies[id(cp.export_item())] = (orig.panel_id, cp)
            return real(job, dest_dir, spec)

        def export(self, fileName=None, toBytes=False, copy=False):
            pid, cp = copies[id(self.item)]
            n = 0
            for item in self.item.listDataItems():
                x = item.getData()[0]
                n = max(n, 0 if x is None else len(x))
            at[pid] = {"points": n, "scans": len(getattr(cp, "_scans", [])),
                       "following": tc.following and tc.nav == nav0,
                       "live_ran": sum(r is live for r in ran),
                       "copy_ran": sum(r is not live for r in ran)}
            with open(fileName, "wb") as fh:
                fh.write(b"png")

        monkeypatch.setattr(w, "_export_offscreen_plots", export_plots)
        monkeypatch.setattr(ImageExporter, "export", export)
        ran.clear()
        got = []
        w._render_recording_plots(rid, str(tmp_path), on_done=got.append)
        assert _process_until(qapp, lambda: got, 15.0)
        assert len(got[0]) == 3, got                  # dev/a chart, derived chart, waterfall
        assert loading == [False]                     # waited for the private re-stream
        assert at[derived]["points"] > 100            # (a) the derived curve was drawn
        assert at[wf]["scans"] == n_scans             # (b) the stored scans landed
        assert at[derived]["copy_ran"] > 100          # (c) the processor COPY ran ...
        assert at[derived]["live_ran"] == 0           # ... the live one never did
        assert all(a["following"] for a in at.values())   # (d) the shared timeline
        assert tc.following and tc.nav == nav0        # never moved, before or after
        assert not any(r is live for r in ran)
    finally:
        w.close()


@pytest.mark.ui
def test_charts_share_a_cross_panel_x_link(qapp, make_window):
    """A manual pan/zoom on one time-chart aligns the others on the X (time) axis, so a
    pressure chart and a temperature chart (split by the one-axis-per-chart rule) still
    correlate over the same time — without looping."""
    w = make_window()
    try:
        db = w.dashboard
        a, b = db.add_panel("chart"), db.add_panel("chart")
        pa, pb = db.panel(a), db.panel(b)
        pa.plot.setXRange(1000.0, 2000.0, padding=0)     # pan chart A — the way pyqtgraph's
        pa.plot.getViewBox().sigRangeChangedManually.emit([True, True])  # drag does it
        qapp.processEvents()
        lo, hi = pb.plot.getViewBox().viewRange()[0]      # chart B follows
        assert lo == pytest.approx(1000.0, abs=1) and hi == pytest.approx(2000.0, abs=1)
    finally:
        w.close()


def _xlink_pair():
    """A bare Dashboard (shown, so the charts have geometry) with the X-link on and two
    time-charts: (area, dashboard, chart A, chart B)."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    area = WorkspaceArea()
    area.resize(1200, 800)
    area.show()
    dash = Dashboard(area, Engine(), DeviceManager([], engine=Engine(), registry=None))
    dash.x_link_enabled = True
    a, b = dash.add_panel("chart"), dash.add_panel("chart")
    return area, dash, dash.panel(a), dash.panel(b)


@pytest.mark.ui
def test_xlink_ignores_autorange(qapp):
    """UC-3: a chart's AUTORANGE is not broadcast over the X-link. Chart A's source stops at
    5 s while chart B's runs to 20 s; A's autorange used to setXRange B onto A's 0..5 s,
    which switched B's own X autorange off, so B froze while its data kept coming (the first
    chart became the master and the siblings stopped scrolling)."""
    from ferrodac.core.reading import Reading
    area, dash, pa, pb = _xlink_pair()
    try:
        dash.add_remote_device("g1", "G1", [("p", "P", "float", "")], [])
        dash.add_remote_device("g2", "G2", [("p", "P", "float", "")], [])
        dash.set_route("g1/p", pa.panel_id, True)
        dash.set_route("g2/p", pb.panel_id, True)
        T = 1.7e9
        for i in range(200):        # g2 (chart B) streams 0..20 s; g1 (chart A) stops at 5 s
            t = T + i * 0.1
            batch = [Reading("g2", "p", t, 1.0)]
            if i < 50:
                batch.append(Reading("g1", "p", t, 2.0))
            for p in dash.panels():
                p.feed(batch)
            qapp.processEvents()
        vb = pb.plot.getViewBox()
        _process_until(qapp, lambda: vb.viewRange()[0][1] >= T + 19)
        assert vb.autoRangeEnabled()[0]                  # B still autoranges its own X
        assert vb.viewRange()[0][1] >= T + 19            # and shows its data past A's 5 s
    finally:
        area.close()


@pytest.mark.ui
def test_xlink_programmatic_range_does_not_move_siblings(qapp):
    """UC-3: a programmatic setXRange (no user gesture) is not broadcast — only a manual
    pan/zoom (pyqtgraph's sigRangeChangedManually) moves the linked siblings."""
    area, _dash, pa, pb = _xlink_pair()
    try:
        vb = pb.plot.getViewBox()
        before = list(vb.viewRange()[0])
        pa.plot.setXRange(1000.0, 2000.0, padding=0)     # programmatic, no manual emit
        qapp.processEvents()
        assert list(vb.viewRange()[0]) == pytest.approx(before)
        assert vb.autoRangeEnabled()[0]                  # B's own autorange untouched
    finally:
        area.close()


@pytest.mark.ui
def test_xlink_y_only_gesture_does_not_broadcast(qapp):
    """UC-3: a drag always reports mask [True, True], so the chart compares X against what
    it last broadcast — a Y-only gesture (X unchanged) does not re-broadcast."""
    area, _dash, pa, _pb = _xlink_pair()
    try:
        calls = []
        dashboard_cb = pa.on_x_range
        pa.on_x_range = lambda t0, t1: (calls.append((t0, t1)), dashboard_cb(t0, t1))
        vb = pa.plot.getViewBox()
        pa.plot.setXRange(1000.0, 2000.0, padding=0)
        assert calls == []                                # programmatic → nothing yet
        vb.sigRangeChangedManually.emit([True, True])     # the pan → one broadcast
        pa.plot.setYRange(0.0, 1.0, padding=0)            # a Y-only change, X as before
        vb.sigRangeChangedManually.emit([True, True])     # the drag's (unchanged-X) emit
        assert len(calls) == 1
        assert calls[0] == pytest.approx((1000.0, 2000.0))
    finally:
        area.close()


@pytest.mark.ui
def test_xlink_y_only_gesture_on_live_chart_does_not_broadcast(qapp):
    """UC-3: a wheel or drag over a LIVE chart's Y axis (AxisItem -> vb.wheelEvent /
    mouseDragEvent with axis=1) leaves X and its autorange alone. It must not broadcast the
    chart's scrolling X: that set_x_range'd every sibling and switched their X autorange
    off, so they froze while the source kept scrolling. The axis-drag emits mask
    [True, True], so only the source's X autorange tells the gesture was Y-only."""
    from ferrodac.core.reading import Reading
    area, dash, pa, pb = _xlink_pair()
    try:
        dash.add_remote_device("g1", "G1", [("p", "P", "float", "")], [])
        dash.add_remote_device("g2", "G2", [("p", "P", "float", "")], [])
        dash.set_route("g1/p", pa.panel_id, True)
        dash.set_route("g2/p", pb.panel_id, True)
        T = 1.7e9

        def stream(i0, i1):                   # both sources stream, 10 batches per second
            for i in range(i0, i1):
                t = T + i * 0.1
                batch = [Reading("g1", "p", t, 2.0), Reading("g2", "p", t, 1.0)]
                for p in dash.panels():
                    p.feed(batch)
                qapp.processEvents()

        stream(0, 50)                         # 0..5 s: both charts autorange their X
        va, vb = pa.plot.getViewBox(), pb.plot.getViewBox()
        assert _process_until(qapp, lambda: va.viewRange()[0][1] >= T + 4.5
                              and vb.viewRange()[0][1] >= T + 4.5)
        calls = []
        dashboard_cb = pa.on_x_range
        pa.on_x_range = lambda t0, t1: (calls.append((t0, t1)), dashboard_cb(t0, t1))
        va.scaleBy(x=None, y=1.1)             # wheel over A's left axis (axis=1) ...
        va.sigRangeChangedManually.emit([False, True])
        va.translateBy(y=0.5)                 # ... and a drag over it: mask says nothing
        va.sigRangeChangedManually.emit([True, True])
        qapp.processEvents()
        assert calls == []                    # Y-only: nothing broadcast
        assert va.autoRangeEnabled()[0]       # the gesture left A's X autorange on
        assert vb.autoRangeEnabled()[0]       # B was not frozen
        stream(50, 150)                       # 5..15 s: B keeps scrolling with its data
        assert _process_until(qapp, lambda: vb.viewRange()[0][1] >= T + 14)
        assert vb.autoRangeEnabled()[0]
    finally:
        area.close()


@pytest.mark.ui
def test_xlink_y_only_gesture_on_follower_does_not_broadcast(qapp):
    """UC-3: a FOLLOWER that adopted a sibling's range (set_x_range) has X autorange off,
    so a wheel or drag over its Y axis cannot be told apart by autorange. It must not
    re-broadcast the adopted range: that froze any sibling still autoranging (here a chart
    added after the linked pan) and moved it off its own data onto the follower's window."""
    from ferrodac.core.reading import Reading
    area, dash, pa, pb = _xlink_pair()
    try:
        T = 1.7e9
        pa.plot.setXRange(T, T + 1.0, padding=0)          # pan A — B follows (set_x_range)
        pa.plot.getViewBox().sigRangeChangedManually.emit([True, True])
        vb = pb.plot.getViewBox()
        assert vb.autoRangeEnabled()[0] is False
        c = dash.add_panel("chart")                       # a chart added AFTER the pan
        pc = dash.panel(c)
        dash.add_remote_device("g3", "G3", [("p", "P", "float", "")], [])
        dash.set_route("g3/p", pc.panel_id, True)
        for i in range(50):                               # its data: T+10 .. T+15 s
            batch = [Reading("g3", "p", T + 10.0 + i * 0.1, 3.0)]
            for p in dash.panels():
                p.feed(batch)
            qapp.processEvents()
        vc = pc.plot.getViewBox()
        assert _process_until(qapp, lambda: vc.viewRange()[0][1] >= T + 10)
        assert vc.autoRangeEnabled()[0]
        calls = []
        dashboard_cb = pb.on_x_range
        pb.on_x_range = lambda t0, t1: (calls.append((t0, t1)), dashboard_cb(t0, t1))
        vb.scaleBy(x=None, y=1.1)                         # wheel over B's left axis ...
        vb.sigRangeChangedManually.emit([False, True])
        vb.translateBy(y=0.5)                             # ... and a drag over it
        vb.sigRangeChangedManually.emit([True, True])
        qapp.processEvents()
        assert calls == []                                # B's adopted X: nothing broadcast
        assert vc.autoRangeEnabled()[0]                   # C still autoranges its X
        assert vc.viewRange()[0][1] >= T + 10             # and still shows its own data
    finally:
        area.close()


@pytest.mark.ui
def test_xlink_autorange_button_relinks(qapp):
    """UC-3: the 'A' (auto-range) button on a linked chart puts the siblings' X back on
    autorange, so it undoes a linked pan for the whole group the way the pan moved it."""
    area, _dash, pa, pb = _xlink_pair()
    try:
        pa.plot.setXRange(1000.0, 2000.0, padding=0)
        pa.plot.getViewBox().sigRangeChangedManually.emit([True, True])   # manual pan
        assert pb.plot.getViewBox().autoRangeEnabled()[0] is False       # B followed it
        pa._pi.autoBtn.clicked.emit(None)                 # the user clicks 'A' on chart A
        assert pa.plot.getViewBox().autoRangeEnabled()[0]
        assert pb.plot.getViewBox().autoRangeEnabled()[0]                # B autoranges again
    finally:
        area.close()


@pytest.mark.ui
def test_chart_dimensional_routing_gate_and_migration(qapp, make_window):
    """One dimension per chart (Option B): a pressure chart refuses a temperature source,
    the routing menu greys it out, and a refused route is MIGRATED to a new sibling chart so
    nothing is silently dropped. This makes the old 'leftover unitless primary + two
    secondaries' bug structurally impossible."""
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        db = w.dashboard
        db._sources["dev/p"] = SourcePort("dev/p", "P", "float", "mbar", "Dev", "device")
        db._sources["dev/t"] = SourcePort("dev/t", "T", "float", "°C", "Dev", "device")
        pid = db.add_panel("chart")
        db.set_route("dev/p", pid, True)
        assert db._sinks[pid].unit == "mbar"                     # chart mirrored its dimension
        assert pid not in [k for k, _ in db.compatible_sinks("dev/t")]   # menu greys out temp
        n_charts = sum(1 for k in db._panels if k.startswith("chart"))
        db.set_route("dev/t", pid, True)                         # route temp anyway → refused
        assert "dev/t" not in db.panel(pid)._curves             # (sync) pressure chart refused it
        assert pid not in db._routes.get("dev/t", set())        # (sync) route dropped, not kept
        # the migration to a sibling chart is DEFERRED (singleShot, to avoid route re-entrancy),
        # so pump the loop until it lands rather than hoping one processEvents() catches it
        assert _process_until(
            qapp, lambda: sum(1 for k in db._panels if k.startswith("chart")) == n_charts + 1)
        charts = [k for k in db._panels if k.startswith("chart")]
        assert len(charts) == n_charts + 1                      # a sibling chart was spawned
        sib = next(db.panel(k) for k in charts
                   if k != pid and db.panel(k)._display_unit == "°C")
        assert "dev/t" in sib._curves                           # temp landed on the sibling
    finally:
        w.close()


@pytest.mark.ui
def test_processor_node_routing(qapp, make_window):
    """A processor is a routable node: added BLANK (no input), bound by routing a
    source into its input port, its outputs are virtual sources, and it's removable.
    (add_processor → ports_changed → the Sources panel rebuild is exercised too.)"""
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        db = w.dashboard
        db._sources["rga/spectrum"] = SourcePort(
            "rga/spectrum", "Spectrum", "trace", "", "dev", "device")
        pid = db.add_processor("gas")                       # blank — no input bound
        proc = db.processor(pid)
        assert proc is not None and proc.input_key is None
        in_key = db.processor_input_key(pid)
        assert in_key in db._sinks and db._sinks[in_key].kind == "processor"
        assert in_key in [k for k, _ in db.compatible_sinks("rga/spectrum")]  # a target
        db.set_route("rga/spectrum", in_key, True)          # route a source in → binds
        assert proc.input_key == "rga/spectrum"
        outs = [sp for sp in db._sources.values() if getattr(sp, "proc_id", "") == pid]
        assert outs and all(sp.kind == "virtual" for sp in outs)   # outputs tagged + routable
        db.set_route("rga/spectrum", in_key, False)         # unroute → unbind
        assert proc.input_key is None
        db.remove_processor(pid)                            # remove → ports gone
        assert in_key not in db._sinks and db.processor(pid) is None
        assert not any(getattr(sp, "proc_id", "") == pid for sp in db._sources.values())
    finally:
        w.close()


@pytest.mark.ui
def test_routing_dimensional_gate(qapp, make_window):
    """A sink that DECLARES a unit only offers itself to dimensionally-compatible
    sources (DESIGN §19.0); a unitless sink accepts any dimension."""
    from ferrodac.ui.workspace import SinkPort, SourcePort
    w = make_window()
    try:
        db = w.dashboard
        db._sources["g/p"] = SourcePort("g/p", "P", "float", "mbar", "dev", "device")
        db._sources["e/v"] = SourcePort("e/v", "V", "float", "V", "dev", "device")
        db._sinks["k/press"] = SinkPort("k/press", "Pressure in", "float", "mbar",
                                        "dev", "device", accepts=frozenset({"float"}))
        db._sinks["k/any"] = SinkPort("k/any", "Any in", "float", "",
                                      "dev", "device", accepts=frozenset({"float"}))
        press = {k for k, _ in db.compatible_sinks("g/p")}
        volt = {k for k, _ in db.compatible_sinks("e/v")}
        assert {"k/press", "k/any"} <= press          # mbar fits the pressure + generic sinks
        assert "k/press" not in volt                  # volts ✗ a pressure-only input
        assert "k/any" in volt                        # but still fits the unitless sink
    finally:
        w.close()


def _bind_fake_processor(db, requires_gui=False):
    """Inject a processor bound to 'dev/src' that records its run thread and maps
    v → v+1 on the derived source 'fp/fp1/out'. Returns (proc, seen-dict)."""
    import threading

    from ferrodac.analysis.processor import Port
    from ferrodac.ui.workspace import SourcePort
    seen = {}

    class FakeProc:
        id = "fp1"
        input_key = "dev/src"

        def __init__(self):
            self.requires_gui = requires_gui

        def process(self, value):
            seen["thread"] = threading.get_ident()
            return {"fp/fp1/out": value + 1.0}

        def outputs(self):
            return [Port("fp/fp1/out", "out", "float", "")]

    proc = FakeProc()
    db._processors["fp1"] = proc
    db._sources["fp/fp1/out"] = SourcePort(
        "fp/fp1/out", "out", "float", "", "", "virtual")
    return proc, seen


def test_processor_runs_off_gui_when_live(qapp, make_window):
    """A scalar reading dispatches to a bound processor (float/bool processors are
    first-class now — was trace-only), and while live process() runs OFF the GUI
    thread, its derived output landing back on the pipeline bus (DESIGN §21.3)."""
    import threading
    import time

    from ferrodac.core.reading import Reading
    w = make_window()
    try:
        db = w.dashboard
        db._is_live = lambda: True
        _proc, seen = _bind_fake_processor(db)
        got = []
        db.data_bus.subscribe(lambda b: got.extend(b))
        db.data_bus.publish(Reading("dev", "src", time.time(), 5.0))  # a SCALAR
        db.data_bus.drain()                          # inline dispatch → offload

        deadline = time.time() + 5
        while time.time() < deadline and not any(r.key == "fp/fp1/out" for r in got):
            qapp.processEvents()
            time.sleep(0.01)
        assert seen.get("thread") and seen["thread"] != threading.get_ident()
        assert any(r.key == "fp/fp1/out" and r.value == 6.0 for r in got)
    finally:
        w.close()


def test_processor_runs_inline_when_parked_or_requires_gui(qapp, make_window):
    """Parked (replay) → process() runs INLINE on the GUI thread so the re-streamed
    slice's derived outputs stay complete/ordered; same for requires_gui."""
    import threading
    import time

    from ferrodac.core.reading import Reading
    w = make_window()
    try:
        db = w.dashboard
        db._is_live = lambda: False                  # parked
        _proc, seen = _bind_fake_processor(db)
        db.data_bus.publish(Reading("dev", "src", time.time(), 5.0))
        db.data_bus.drain()                          # inline dispatch → inline compute
        assert seen.get("thread") == threading.get_ident()   # ran on the GUI thread
    finally:
        w.close()


def test_source_card_origin_badge(qapp):
    """Every source card carries a local/cloud/stored/derived origin badge, so it's
    never ambiguous who is streaming (this machine vs a remote client)."""
    import types

    from ferrodac.ui.app import _origin_badge
    def port(kind, proc_id=""):
        return types.SimpleNamespace(kind=kind, proc_id=proc_id)
    assert _origin_badge(port("device"))[0] == "⬤ Local"
    assert _origin_badge(port("remote"))[0] == "☁ Cloud"
    assert _origin_badge(port("historic"))[0] == "🕓 Stored"
    assert _origin_badge(port("virtual"))[0] == "⌁ Input"
    assert _origin_badge(port("virtual", proc_id="gas1"))[0] == "ƒ Derived"


@pytest.mark.ui
def test_mainwindow_with_extensions(qapp, tmp_path, make_window):
    """The startup seam: MainWindow takes an ExtensionManager and the Extensions menu
    opens its dialog (main() now wires this — the suite otherwise builds MainWindow
    directly, so cover it here)."""
    from ferrodac.extensions import ExtensionManager
    from ferrodac.ui.extensions_view import ExtensionsDialog
    mgr = ExtensionManager(str(tmp_path / "ext"))
    w = make_window(extensions=mgr)
    try:
        assert w._extensions is mgr and w._ensure_ext_manager() is mgr
        dlg = ExtensionsDialog(w._ensure_ext_manager(), w)   # the menu's target builds
        dlg.deleteLater()
    finally:
        w.close()


@pytest.mark.ui
def test_export_config_dialog(qapp):
    """The export dialog reads back its spec, with the theme it shows (Light for a
    spec without one); toggling a per-panel override OFF means 'use the project
    default' (None); the project-default form has no override toggle."""
    from ferrodac.ui.panels import ExportConfigDialog
    dlg = ExportConfigDialog({"width": 1920, "height": 1080, "dpi": 150},
                             render_preview=lambda s: None,
                             overridable=True, overriding=True)
    try:
        assert (dlg._w.value(), dlg._h.value(), dlg._dpi.value()) == (1920, 1080, 150)
        assert dlg.result_spec() == {"width": 1920, "height": 1080, "dpi": 150,
                                     "theme": "light"}
        dlg._override.setChecked(False)
        assert dlg.result_spec() is None                  # → fall back to project default
    finally:
        dlg.deleteLater()
    d2 = ExportConfigDialog({"width": 1600, "height": 0, "dpi": 96},
                            render_preview=lambda s: None, overridable=False)
    try:
        assert d2._override is None                        # project default: no toggle
        assert d2.result_spec() == {"width": 1600, "height": 0, "dpi": 96,
                                    "theme": "light"}
    finally:
        d2.deleteLater()


@pytest.mark.ui
def test_export_spec_resolution_and_roundtrip(qapp, make_window):
    """Effective spec = built-in ← project default ← per-panel override, and the
    layout JSON round-trips both."""
    from ferrodac.ui.workspace import EXPORT_DEFAULT
    w = make_window()
    try:
        db = w.dashboard
        pid = db.add_panel("chart")
        panel = db.panel(pid)
        assert db.export_spec_for(panel) == EXPORT_DEFAULT          # nothing set yet
        db.export_default = {"width": 2000, "dpi": 200}
        eff = db.export_spec_for(panel)
        assert eff["width"] == 2000 and eff["dpi"] == 200 and eff["height"] == 0
        panel.export_spec = {"width": 3000}                          # per-panel wins
        eff = db.export_spec_for(panel)
        assert eff["width"] == 3000 and eff["dpi"] == 200
        layout = db.export_layout()
        assert layout["export_default"] == {"width": 2000, "dpi": 200}
        entry = next(p for p in layout["panels"] if p["id"] == pid)
        assert entry["export_spec"] == {"width": 3000}
        db.import_layout(layout)                                     # restores both
        assert db.export_default == {"width": 2000, "dpi": 200}
        assert db.panel(pid).export_spec == {"width": 3000}
    finally:
        w.close()


@pytest.mark.ui
def test_dev_journal_table_from_curated_sources(qapp, make_window):
    """/dev app side: the instruments table lists the DEVICES behind the curated
    sources (deduped per device), merging descriptor provenance with user metadata."""
    from ferrodac.core.device import DeviceDescriptor, Interface
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        descs = [
            DeviceDescriptor("sim:rga:1", "qms", "RGA", Interface(kind="sim"),
                             hardware_id="SIM-RGA-1", model="Q200", firmware="1.2",
                             manufacturer="Ferrovac", cal_date="2026-01-15",
                             cal_due="2027-01-15", cal_cert="CAL-1"),
            DeviceDescriptor("sim:gauge:1", "gauge", "Gauge", Interface(kind="sim"),
                             hardware_id="SIM-GAUGE-1", model="SimGauge 6",
                             manufacturer="Ferrovac"),
        ]
        w.manager.active_descriptors = lambda: descs
        # two channels of the RGA device + one of the gauge → curate all three
        for key, dev in (("sim:rga:1/spectrum", "RGA"), ("sim:rga:1/total", "RGA"),
                         ("sim:gauge:1/ch1", "Gauge")):
            w.dashboard._sources[key] = SourcePort(key, key.split("/")[-1],
                                                   "float", "", dev, "device")
        w.dashboard.set_source_lens({"sim:rga:1/spectrum", "sim:rga:1/total",
                                     "sim:gauge:1/ch1"})
        w._device_meta().set("SIM-RGA-1", {"asset_tag": "LAB-007"})  # user fills the gap

        md = w._device_journal_markdown()
        assert "## Instruments" in md
        assert md.count("| RGA |") == 1, md         # one row despite two curated channels
        assert "| Gauge |" in md
        assert "SIM-RGA-1" in md and "Q200" in md
        assert "2026-01-15 → due 2027-01-15 (CAL-1)" in md
        assert "LAB-007" in md                        # user metadata merged in
    finally:
        w.close()


@pytest.mark.ui
def test_meta_front_matter_block(qapp, make_window):
    """/meta app side: a report header that self-populates experiment, instruments
    (from the curated devices), recordings count and the ferroDAC version."""
    from ferrodac.core.device import DeviceDescriptor, Interface
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        descs = [DeviceDescriptor("sim:rga:1", "qms", "RGA", Interface(kind="sim"),
                                  hardware_id="SIM-RGA-1", model="Q200")]
        w.manager.active_descriptors = lambda: descs
        w.dashboard._sources["sim:rga:1/spectrum"] = SourcePort(
            "sim:rga:1/spectrum", "spectrum", "float", "", "RGA", "device")
        w.dashboard.set_source_lens({"sim:rga:1/spectrum"})

        md = w._run_meta_markdown()
        for field in ("**Experiment**", "**Date**", "**Experimenter(s)**",
                      "**Sample**", "**Instruments**", "**Recordings**", "**Software**"):
            assert field in md, (field, md)
        assert "| **Instruments** | RGA |" in md, md
        assert "ferroDAC" in md
        assert md.count("| **Recordings** | — |") == 1   # no recordings yet
    finally:
        w.close()


@pytest.mark.ui
def test_list_recordings_respects_project_lens(qapp, make_window):
    """/rec offers only the active project's recordings (the marker lens) plus
    unfiled ones — never recordings filed under a different project."""
    from ferrodac.core.tag import RECORDING
    w = make_window()
    try:
        ms = w.dashboard.markers
        a = ms.add(100.0, kind=RECORDING, label="A", projects=["pA"]); ms.update(a, t_end=160.0)
        b = ms.add(200.0, kind=RECORDING, label="B", projects=["pB"]); ms.update(b, t_end=260.0)
        u = ms.add(300.0, kind=RECORDING, label="U", projects=[]);     ms.update(u, t_end=360.0)
        ms.set_lens(["pA"])                                # active project = pA
        assert {r["label"] for r in w._list_recordings()} == {"A", "U"}   # not "B"
        ms.set_lens(None)                                  # "show all tags" → every rec
        assert {r["label"] for r in w._list_recordings()} == {"A", "B", "U"}
    finally:
        w.close()


@pytest.mark.ui
def test_historic_source_device_qualified_label(qapp, make_window):
    """End to end: a recorded source with a stored device record surfaces in the
    dashboard as a historic port whose label is device-qualified ('ch1 · Sim Gauge
    A'), not the bare 'ch1'. Exercises the store → _historic_sources → SourcePort path."""
    w = make_window()
    try:
        if w.store_writer is None:
            pytest.skip("durable store unavailable")
        st = w.store_writer.store
        st.add_source("sim:gauge:A/ch1", name="ch1", unit="mbar")
        st.put_device("sim:gauge:A", {"name": "Sim Gauge A"})
        st.emit_device_meta("sim:gauge:A", 0.0, "name", "Sim Gauge A")
        w.dashboard._rebuild_device_ports()                 # pick up the historic source
        # the source-info resolve is ASYNC now (off-GUI warm) → pump until it lands
        assert _process_until(
            qapp, lambda: w.dashboard._sources.get("sim:gauge:A/ch1") is not None)
        port = w.dashboard._sources.get("sim:gauge:A/ch1")
        assert port is not None and port.kind == "historic"
        assert port.label == "ch1 · Sim Gauge A", port.label
    finally:
        w.close()


@pytest.mark.ui
def test_timeline_sources_qualified_and_no_derived(qapp, make_window):
    """Timeline source names: historic channels are device-qualified ('ch1 · Sim
    Gauge A'), and derived (processor-output) sources are excluded — they aren't
    persisted, so they must not show as historic channels."""
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        if w.store_writer is None:
            pytest.skip("durable store unavailable")
        st = w.store_writer.store
        st.add_source("sim:gauge:A/ch1", name="ch1", unit="mbar")
        st.put_device("sim:gauge:A", {"name": "Sim Gauge A"})
        st.emit_device_meta("sim:gauge:A", 0.0, "name", "Sim Gauge A")
        dp = SourcePort("gas1/model", "model", "trace", "", "Gas 1", "virtual")
        dp.proc_id = "gas1"                                  # a processor output
        w.dashboard._sources["gas1/model"] = dp

        # the source-info resolve is ASYNC now (off-GUI warm) → pump until qualified
        assert _process_until(
            qapp,
            lambda: w._timeline_sources().get("sim:gauge:A/ch1") == "ch1 · Sim Gauge A")
        names = w._timeline_sources()
        assert names.get("sim:gauge:A/ch1") == "ch1 · Sim Gauge A"   # historic qualified
        assert "gas1/model" not in names                            # derived excluded
        assert "gas1/model" not in w.dashboard.source_names()
    finally:
        w.close()


@pytest.mark.ui
def test_dev_journal_includes_historic_only_device(qapp, make_window):
    """/dev lists a historic-only device (no longer connected) from the store's frozen
    provenance record, with its point-in-time metadata (calibration, asset tag)."""
    w = make_window()
    try:
        if w.store_writer is None:
            pytest.skip("durable store unavailable")
        st = w.store_writer.store
        st.add_source("sim:rga:9/spectrum", name="spectrum", unit="mbar")
        st.put_device("sim:rga:9", {"name": "Old RGA", "device_id": "sim:rga:9",
                                    "instance_id": "sim:rga:9", "serial": "RGA-9",
                                    "model": "Q200", "cal_due": "2027-01-01",
                                    "asset_tag": "LAB-009"})
        st.emit_device_meta("sim:rga:9", 0.0, "name", "Old RGA")
        w.dashboard._rebuild_device_ports()                  # historic port appears
        # the source-info resolve is ASYNC now (off-GUI warm) → pump until it lands
        assert _process_until(
            qapp, lambda: w.dashboard._sources.get("sim:rga:9/spectrum") is not None)
        w.dashboard.set_source_lens({"sim:rga:9/spectrum"})  # curate it
        md = w._device_journal_markdown()
        assert "Old RGA" in md and "RGA-9" in md and "Q200" in md
        assert "LAB-009" in md and "2027-01-01" in md
        assert md.count("| Old RGA |") == 1
    finally:
        w.close()


@pytest.mark.ui
def test_dev_journal_reconciles_live_and_historic(qapp, make_window):
    """A device present BOTH live and in the store (same uuid) appears once in /dev."""
    from ferrodac.core.device import DeviceDescriptor, Interface
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    try:
        if w.store_writer is None:
            pytest.skip("durable store unavailable")
        d = DeviceDescriptor("sim:g:1", "gauge", "Gauge", Interface(kind="sim"),
                             uuid="uuid-1", hardware_id="SG-1", model="SG6")
        w.manager.active_descriptors = lambda: [d]
        w.dashboard._sources["uuid-1/ch1"] = SourcePort(
            "uuid-1/ch1", "ch1", "float", "", "Gauge", "device")
        st = w.store_writer.store
        st.put_device("uuid-1", {"name": "Gauge", "uuid": "uuid-1",
                                 "instance_id": "sim:g:1", "serial": "SG-1"})
        w.dashboard.set_source_lens({"uuid-1/ch1"})
        rows = w._journal_devices()
        assert len(rows) == 1 and rows[0]["serial"] == "SG-1"
    finally:
        w.close()


@pytest.mark.ui
def test_timeline_recenter_past_keeps_window_width(qapp, make_window):
    """Double-clicking the finder to jump into the PAST while in grow mode must not
    collapse the window to a line (regression: park() left the grow-anchor at launch,
    so parking before it made window = (head, head)), and keeps the current grow
    span (not the stale slide width tc.width)."""
    w = make_window()
    try:
        if w.time_context is None:
            pytest.skip("durable store unavailable")
        tc = w.time_context
        tc.grow = True
        tc.anchor = tc.head - 3600                   # an hour-wide grow window
        w._open_timeline()
        qapp.processEvents()
        tl = w._timeline_win
        span = tc.window[1] - tc.window[0]
        assert span > tc.width                       # wider than the slide width
        past = tc.head - 7200                         # two hours back
        tl._recenter(past)                           # the double-click handler
        t0, t1 = tc.window
        assert abs((t1 - t0) - span) < 1e-3, (t0, t1)   # NOT collapsed; width kept
        assert t0 < past < t1                        # window straddles the click
    finally:
        w.close()


@pytest.mark.ui
def test_devices_opens_as_window(qapp, make_window):
    """The Devices manager opens as a standalone window (not a dock), single-instance,
    and clears its ref on close."""
    from ferrodac.ui.app import DevicesPanel
    w = make_window()
    try:
        assert getattr(w, "_devices_win", None) is None
        w._open_devices()
        win = w._devices_win
        assert win is not None and isinstance(win.centralWidget(), DevicesPanel)
        w._open_devices()                            # single-instance: same window
        assert w._devices_win is win
        win.close()
        qapp.processEvents()
        assert w._devices_win is None                # destroyed → ref cleared
    finally:
        w.close()


@pytest.mark.ui
def test_navigator_preserves_expand_state(qapp, make_window):
    """The unified navigator keeps a section's expand/collapse state across an
    imperative refresh (and still surfaces a newly-dropped item)."""
    import os
    w = make_window()
    try:
        nav = w.navigator
        p = w._project_mgr.active
        assert nav.is_section_expanded("Docs")           # expanded by default (first build)
        nav._active_section("Docs").setExpanded(False)   # user collapses it
        assert not nav.is_section_expanded("Docs")
        open(os.path.join(p.docs_dir, "n.txt"), "w").write("x")
        nav.refresh()                                    # rebuild
        assert not nav.is_section_expanded("Docs")       # stayed collapsed
        assert len(nav.section_items("Docs")) == 1        # new item present
    finally:
        w.close()


@pytest.mark.ui
def test_navigator_builds_with_bundled_actions(qapp, tmp_path):
    """The navigator takes ONE ProjectActions bundle (not 18 loose callbacks) and
    builds/refreshes with safe no-op defaults — independently of the whole app."""
    from ferrodac.core.projects import ProjectManager
    from ferrodac.ui.docks import ProjectActions, ProjectNavigator
    mgr = ProjectManager(str(tmp_path / "reg.json"))
    mgr.track(str(tmp_path / "P"), "P")
    nav = ProjectNavigator(mgr, ProjectActions())        # all defaults
    try:
        nav.refresh()                                    # no crash with no-op verbs
        nav.actions.share("x")                           # default no-op, no crash
        assert callable(nav.actions.activate)
        got = []
        nav2 = ProjectNavigator(mgr, ProjectActions(activate=got.append))
        nav2.actions.activate("pid42")                   # a wired verb fires
        assert got == ["pid42"]
        nav2.deleteLater()
    finally:
        nav.deleteLater()


def test_device_added_signal_only_on_user_add(qapp):
    """`device_added` fires only for an explicit user add (the Devices panel), so the
    UI auto-curates a new device's channels then — never on a discovery/session re-add
    (which would re-add channels a user curated out on every restart). #6."""
    from ferrodac.core.manager import DeviceManager

    class _Dev:
        instance_id = "sim:x"
        def connect(self):
            pass

    mgr = DeviceManager([])
    got = []
    mgr.device_added.connect(got.append)

    mgr._available["sim:x"] = _Dev()
    mgr.add("sim:x")                       # discovery/restore path → no signal
    assert got == []

    mgr._available["sim:x"] = _Dev()       # (re-inject; add popped it)
    mgr.add("sim:x", user=True)            # explicit user add → signal
    assert got == ["sim:x"]


def test_navigator_channel_rows_show_human_labels(qapp):
    """Curated channels store only the source key (a device UUID); the Workspace list
    must render a device-qualified NAME via label_for, with the key kept as tooltip."""
    from ferrodac.ui.docks import ProjectActions, ProjectNavigator

    class _Mgr:
        active = None
        def projects(self):
            return []

    class _Proj:
        def sources(self):
            return ["91319bc8-e7f6-44c2-805f-435b15c90b43/temp",           # bare key
                    {"key": "a3b34a85-1929-4ac2-8df0-fb6f46849722/iout"}]  # dict, no label

    names = {"91319bc8-e7f6-44c2-805f-435b15c90b43/temp": "temp · Sim Thermometer 2",
             "a3b34a85-1929-4ac2-8df0-fb6f46849722/iout": "iout · Keithley 6221"}
    nav = ProjectNavigator(_Mgr(), ProjectActions(label_for=lambda k: names.get(k, k)))
    try:
        rows = nav._channel_rows(_Proj())
        assert [text for text, _p, _tip in rows] == \
            ["temp · Sim Thermometer 2", "iout · Keithley 6221"]
        assert [tip for _t, _p, tip in rows] == list(names)   # raw key stays as tooltip
    finally:
        nav.deleteLater()


def test_navigator_click_switches_project(qapp, make_window):
    """Clicking an (inactive) project row routes to _switch_project."""
    import tempfile
    from qtpy.QtCore import Qt
    w = make_window()
    try:
        nav = w.navigator
        p = w._project_mgr.track(tempfile.mkdtemp(), "Exp 2")
        nav.refresh()
        root = nav._tree.invisibleRootItem()
        target = next(root.child(i) for i in range(root.childCount())
                      if (root.child(i).data(0, Qt.UserRole) or {}).get("id") == p.id)
        nav._on_clicked(target)                          # deferred switch
        qapp.processEvents()                             # let the singleShot fire
        assert w._project_mgr.active.id == p.id
    finally:
        w.close()


@pytest.mark.ui
def test_navigator_context_actions(qapp, make_window):
    """Right-click menu: Share for a local project, Clone for a hub project with a
    remote, and a section's add action."""
    w = make_window()
    try:
        nav = w.navigator
        local = w._project_mgr.active                    # a LOCAL project
        share = [l for l, _ in nav._actions_for({"t": "project", "id": local.id})]
        assert any("Rename" in l for l in share) and any("Share" in l for l in share)
        assert any("Remove" in l for l in share)
        rec = {"id": "hubY", "name": "Y", "version": 1, "git_remote": "http://x/y.git",
               "sources": [], "windows": [], "layouts": {}, "deleted": False}
        w._project_mgr.apply_hub_record(rec)
        clone = [l for l, _ in nav._actions_for({"t": "project", "id": "hubY"})]
        assert any("Clone" in l for l in clone)
        sec = [l for l, _ in nav._actions_for({"t": "section", "name": "Bookmarks"})]
        assert any("Add bookmark" in l for l in sec)
        # an item exposes its edit verbs
        lay = [l for l, _ in nav._actions_for({"t": "layout", "path": "/x/Overview.json"})]
        assert {"✎ Rename", "⧉ Duplicate", "✕ Delete"} <= set(lay)
    finally:
        w.close()


@pytest.mark.ui
def test_navigator_action_bar_and_edit_dispatch(qapp, make_window):
    """Selecting a node populates the context-sensitive bottom bar; the edit
    dispatcher applies duplicate/delete via the Project model (delete confirmed)."""
    w = make_window()
    try:
        nav = w.navigator
        p = w._project_mgr.active
        open(p.layout_path("overview"), "w").write("{}")
        nav.refresh()
        sit = nav._active_section("Layouts")
        sit.setExpanded(True)
        sit.child(0).setSelected(True)
        nav._update_action_bar()
        bar = [nav._action_bar.itemAt(i).widget().text()
               for i in range(nav._action_bar.count())
               if nav._action_bar.itemAt(i).widget() is not None]
        assert any("Rename" in t for t in bar) and any("Delete" in t for t in bar)
        # dispatcher: duplicate (no dialog), then delete (confirm patched True)
        path = p.layout_path("overview")
        w._navigator_edit("duplicate_layout", {"path": path})
        assert len(p.layouts()) == 2
        w._confirm = lambda _t: True
        w._navigator_edit("delete_layout", {"path": path})
        assert "overview" not in p.layouts()
    finally:
        w.close()


@pytest.mark.ui
def test_hub_button_reflects_real_link_state(qapp, make_window):
    """The Cloud button colour follows the ACTUAL gRPC link, not an assumption:
    connecting=amber, connected=green, error=red, offline clears. The mode/intent
    signal (_on_hub_connection) must NOT turn it green on its own."""
    w = make_window()
    try:
        btn = w.main_toolbar.widgetForAction(w.hub_action)
        w._on_hub_connection(True)                       # intent only — no assumption
        assert "3fb950" not in (btn.styleSheet() or "")
        w._on_hub_link("connecting", "…")
        assert "d29922" in btn.styleSheet()              # amber
        w._on_hub_link("connected", "ok")
        assert "3fb950" in btn.styleSheet()              # green (real)
        w._on_hub_link("error", "boom")
        assert "f85149" in btn.styleSheet()              # red
        w._on_hub_link("offline", "")
        assert btn.styleSheet() == ""                    # cleared
    finally:
        w.close()


@pytest.mark.ui
def test_hub_link_state_aggregation(qapp, make_window):
    """The real link state aggregates per-role gRPC reports: connecting until a role
    reports, connected if any role is up, error if all are down."""
    w = make_window()
    try:
        hub = w.hub
        seen = []
        hub.link_state.connect(lambda s, _d: seen.append(s))
        hub._link = {}
        assert hub._overall_link() == "connecting"
        hub._state_cb("agent")(False, "down")
        assert hub._overall_link() == "error" and seen[-1] == "error"
        hub._state_cb("viewer")(True, "up")
        assert hub._overall_link() == "connected" and seen[-1] == "connected"
    finally:
        w.close()


@pytest.mark.ui
def test_hub_autoconnect_gating(qapp, make_window):
    """maybe_autoconnect reconnects only when the persisted flag is set (and uses the
    saved address/roles). hub.connect_to_hub is stubbed so no real network happens."""
    from ferrodac.ui._common import app_settings
    w = make_window()
    try:
        if not w.hub.available:
            pytest.skip("grpcio unavailable")
        s = app_settings()
        calls = []
        w.hub.connect_to_hub = lambda *a: calls.append(a)
        s.setValue("hub/autoconnect", False)
        w.maybe_autoconnect()
        assert calls == []                               # off → nothing
        s.setValue("hub/autoconnect", True)
        s.setValue("hub/addr", "host:1234")
        s.setValue("hub/agent", True); s.setValue("hub/viewer", False)
        w.maybe_autoconnect()
        assert calls and calls[-1] == ("host:1234", True, False)
    finally:
        s.setValue("hub/autoconnect", False)             # don't leak to other tests/app
        for k in ("hub/addr", "hub/agent", "hub/viewer"):
            s.remove(k)                                  # a remembered address made a
        #                                                  later window "hub set up"
        w.close()


@pytest.mark.ui
def test_config_dialog_renders_text_and_secret_options(qapp, make_window):
    """The device config dialog renders Option(kind='text'/'secret') as a line edit
    / masked line edit (so a cloud account's server + key are GUI-editable), and
    editing applies via set_option."""
    from qtpy.QtCore import QThread
    from qtpy.QtWidgets import QLineEdit
    from ferrodac.ui.app import ConfigDialog
    from ferrodac.devices.shelly_cloud import ShellyCloud
    w = make_window()
    try:
        acc = ShellyCloud()
        w.manager._active[acc.instance_id] = acc          # so descriptor() finds it
        dlg = ConfigDialog(w.manager, acc.instance_id, w)
        edits = dlg.findChildren(QLineEdit)
        server = next(e for e in edits if e.placeholderText() == "Server")
        auth = next(e for e in edits if e.placeholderText() == "Auth key")
        assert server.echoMode() == QLineEdit.Normal       # free text
        assert auth.echoMode() == QLineEdit.Password        # masked secret
        server.setText("host.shelly.cloud")
        server.editingFinished.emit()                       # apply via set_option (async, off-thread)
        for _ in range(300):                                # let the worker apply + report back
            if acc._option_values.get("server") == "host.shelly.cloud":
                break
            qapp.processEvents(); QThread.msleep(10)
        assert acc._option_values["server"] == "host.shelly.cloud"
        dlg.close()
    finally:
        w.close()


@pytest.mark.ui
def test_async_config_option_applied_off_gui_thread(qapp):
    """A device that opts into async_config has set_option applied on a WORKER
    thread (so a cloud account's network enumeration never freezes the GUI), and
    the manager re-emits active_changed once it completes."""
    import threading
    from qtpy.QtCore import QThread
    from ferrodac.core.manager import DeviceManager

    gui_thread = QThread.currentThread()
    seen = {}
    release = threading.Event()

    class _AsyncDev:
        instance_id = "async:1"
        async_config = True

        def set_option(self, key, value):
            seen["thread"] = QThread.currentThread()
            release.wait(2.0)                           # block inside set_option
            seen[key] = value

    mgr = DeviceManager([])
    dev = _AsyncDev()
    mgr._active[dev.instance_id] = dev
    fired = []
    mgr.active_changed.connect(lambda: fired.append(True))
    mgr.set_option(dev.instance_id, "auth_key", "secret")   # must return at once...
    for _ in range(200):                                # ...while the worker sits in set_option
        if "thread" in seen:
            break
        qapp.processEvents(); QThread.msleep(10)
    assert seen.get("thread") is not None               # the worker reached set_option
    assert seen["thread"] is not gui_thread             # ...off the GUI thread
    assert "auth_key" not in seen and not fired         # caller did NOT wait for it (no freeze)
    release.set()                                       # let the worker finish
    for _ in range(300):
        if fired:
            break
        qapp.processEvents(); QThread.msleep(10)
    assert seen.get("auth_key") == "secret"             # the option WAS applied
    assert fired                                        # ...and the UI refreshed after


@pytest.mark.ui
def test_resolve_path_also_applies_async_config_off_gui(qapp):
    """The session-restore / discovery RESOLVE path (_apply_device_config) must offload
    an async_config device too — else a cloud enumeration that sleeps freezes the GUI on
    every discovery tick (the Shelly ~2 s watchdog stall)."""
    import threading
    from qtpy.QtCore import QThread
    from ferrodac.core.device import Option
    from ferrodac.core.manager import DeviceManager

    gui_thread = QThread.currentThread()
    seen = {}
    release = threading.Event()

    class _AsyncDev:
        instance_id = "async:2"
        async_config = True
        def describe(self):                             # restore reads option kinds
            return types.SimpleNamespace(
                options=[Option("auth_key", "Auth key", kind="secret")])
        def set_option(self, key, value):
            seen["thread"] = QThread.currentThread()
            release.wait(2.0)                           # block inside set_option
            seen[key] = value

    mgr = DeviceManager([])
    dev = _AsyncDev()
    mgr._active[dev.instance_id] = dev
    mgr._apply_device_config(dev.instance_id, {"options": {"auth_key": "s"}})   # resolve path
    for _ in range(200):
        if "thread" in seen:
            break
        qapp.processEvents(); QThread.msleep(10)
    assert seen.get("thread") is not None and seen["thread"] is not gui_thread  # off-GUI
    assert "auth_key" not in seen                       # caller did NOT block
    release.set()
    for _ in range(300):
        if seen.get("auth_key"):
            break
        qapp.processEvents(); QThread.msleep(10)
    assert seen.get("auth_key") == "s"


@pytest.mark.ui
def test_driver_config_panel_embeds_and_checks(qapp, monkeypatch, make_window):
    """A driver-registered config panel is embedded in ConfigDialog (AUGMENTING the
    standard sections — the declarative server/key fields still render), and its
    Check button runs the device's check off the GUI thread and shows the result."""
    from qtpy.QtCore import QThread
    from qtpy.QtWidgets import QLineEdit
    from ferrodac.ui.app import ConfigDialog
    from ferrodac.ui.device_config import DEVICE_CONFIG_WIDGETS, ShellyConfigWidget
    from ferrodac.devices import shelly_cloud as scmod
    from ferrodac.devices.shelly_cloud import ShellyCloud
    assert DEVICE_CONFIG_WIDGETS.get("shelly_cloud") is ShellyConfigWidget  # auto-registered
    _LIST = {"devices": {"aa01": {"category": "sensor", "name": "S", "room_id": 3,
             "ss": {"status": {"temperature:0": {"tC": 20.0}, "humidity:0": {"rh": 40}}}}}}
    _ROOMS = {"rooms": {"3": {"id": 3, "name": "Lab"}}}
    monkeypatch.setattr(scmod.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(scmod, "_get",
                        lambda s, p, q, **_: _ROOMS if "room" in p else _LIST)
    w = make_window()
    try:
        acc = ShellyCloud()
        acc._option_values["server"] = "x"; acc._option_values["auth_key"] = "k"
        w.manager._active[acc.instance_id] = acc
        dlg = ConfigDialog(w.manager, acc.instance_id, w)
        panel = dlg._driver_panel
        assert isinstance(panel, ShellyConfigWidget)               # embedded
        edits = dlg.findChildren(QLineEdit)
        assert any(e.placeholderText() == "Server" for e in edits)  # standard options STILL render
        panel._btn.click()                                          # off-thread check
        for _ in range(300):
            t = panel._status.text()
            if "✓" in t or "✗" in t:
                break
            qapp.processEvents(); QThread.msleep(10)
        assert "✓" in panel._status.text() and "2 channel" in panel._status.text()
        dlg.close()
    finally:
        w.close()


@pytest.mark.ui
def test_config_panel_can_own_options(qapp, make_window):
    """A panel with owns_options=True suppresses the dialog's auto-rendered Options
    (it draws them itself), while still being embedded."""
    from qtpy.QtWidgets import QLineEdit
    from ferrodac.ui.app import ConfigDialog
    from ferrodac.ui.device_config import DEVICE_CONFIG_WIDGETS, DeviceConfigWidget
    from ferrodac.core.base import BaseDevice
    from ferrodac.core.device import Interface, Option

    class FakeDev(BaseDevice):
        driver = "fake_owns"
        def __init__(self):
            super().__init__("fake:1", "Fake", Interface(kind="sim"),
                             options=[Option("host", "Host", kind="text")])
        def _connect(self):
            pass

    class FakePanel(DeviceConfigWidget):
        driver = "fake_owns"
        owns_options = True

    DEVICE_CONFIG_WIDGETS["fake_owns"] = FakePanel
    w = make_window()
    try:
        dev = FakeDev()
        w.manager._active[dev.instance_id] = dev
        dlg = ConfigDialog(w.manager, dev.instance_id, w)
        assert isinstance(dlg._driver_panel, FakePanel)            # panel embedded
        assert not any(e.placeholderText() == "Host"               # auto option SUPPRESSED
                       for e in dlg.findChildren(QLineEdit))
        dlg.close()
    finally:
        DEVICE_CONFIG_WIDGETS.pop("fake_owns", None)
        w.close()


@pytest.mark.ui
def test_device_op_failure_reaches_status_bar(qapp, make_window):
    """A failed device op (manager.device_op_failed) is shown in the status bar, with
    the device's name (its id when the manager does not know it)."""
    w = make_window()
    try:
        w.manager.device_op_failed.emit("x", "write sp", "boom")
        msg = w.statusBar().currentMessage()
        assert "boom" in msg
        assert "x: write sp failed" in msg
    finally:
        w.close()


def _recording_psu(writes):
    """The fake bench PSU with its hardware _write replaced by a recorder of
    (sink_id, value, thread name)."""
    import threading
    from ferrodac.devices.fake import FakePowerSupply
    dev = FakePowerSupply.discover()[0]
    dev._write = lambda sink, value: writes.append(
        (sink.id, value, threading.current_thread().name))
    return dev


@pytest.mark.ui
def test_open_layout_does_not_actuate(qapp, make_window):
    """Opening a layout whose saved session has the PSU enabled writes NOTHING to the
    instrument: the saved value is only announced in the status bar (SP-2)."""
    import json
    w = make_window()
    try:
        writes = []
        dev = _recording_psu(writes)
        w.manager.add_user_device(dev, user=False)
        assert _process_until(qapp, lambda: dev.status.value == "connected")
        path = w._project_mgr.active.layout_path("Actuate")
        w._write_session(path)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        entry = next(e for e in data["devices"] if e["uuid"] == dev.uuid)
        entry["sink_values"] = {"enable": True}
        data["devices"] = [entry]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        w._open_layout(path)
        assert _process_until(
            qapp, lambda: "Saved outputs not applied" in w.statusBar().currentMessage())
        assert "enable=on" in w.statusBar().currentMessage()
        assert writes == []
    finally:
        w.close()


@pytest.mark.ui
def test_config_dialog_apply_saved_outputs(qapp, monkeypatch, make_window):
    """The device dialog lists the saved outputs that differ; Apply (after the confirm)
    writes exactly those, setpoints before toggles, off the GUI thread, and the card
    then hides."""
    from qtpy.QtWidgets import QMessageBox, QPushButton
    from ferrodac.ui import docks
    from ferrodac.ui.app import ConfigDialog
    asked = []

    def _yes(*a, **k):
        asked.append(a[2] if len(a) > 2 else "")
        return QMessageBox.Yes

    monkeypatch.setattr(docks.QMessageBox, "question", staticmethod(_yes))
    w = make_window()
    try:
        writes = []
        dev = _recording_psu(writes)
        dev.set_uuid(w.manager.registry.register(dev.fingerprint, friendly=dev.name))
        w.manager._active[dev.instance_id] = dev           # so descriptor() finds it
        w.manager.request_devices([{
            "uuid": dev.uuid, "driver": dev.driver, "hardware_id": "SIM-PSU-0001",
            "friendly": dev.name, "options": {}, "rate_hz": None,
            "sink_values": {"enable": True, "voltage": 24}}])
        assert writes == []
        dlg = ConfigDialog(w.manager, dev.instance_id, w)
        assert dlg._saved_card is not None and not dlg._saved_card.isHidden()
        btn = next(b for b in dlg.findChildren(QPushButton)
                   if b.text() == "Apply saved outputs…")
        btn.click()
        assert asked and "Set Voltage" in asked[0] and "Enable" in asked[0]
        assert _process_until(qapp, lambda: len(writes) == 2)
        assert [(s, v) for s, v, _t in writes] == [("voltage", 24.0), ("enable", True)]
        assert all(t != "MainThread" for _s, _v, t in writes)
        assert _process_until(qapp, lambda: dlg._saved_card.isHidden())
        assert w.manager.saved_outputs(dev.instance_id) == []
        dlg.close()
    finally:
        w.close()


@pytest.mark.ui
def test_config_dialog_saved_outputs_failure_and_discard(qapp, monkeypatch, make_window):
    """A failed saved-output write is shown in the card and the status bar and stays
    listed; Discard forgets it without writing and hides the card."""
    from qtpy.QtWidgets import QMessageBox, QPushButton
    from ferrodac.ui import docks
    from ferrodac.ui.app import ConfigDialog
    monkeypatch.setattr(docks.QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    w = make_window()
    try:
        writes = []
        dev = _recording_psu(writes)

        def _refuse(sink, value):
            writes.append(sink.id)
            if sink.id == "voltage":
                raise RuntimeError("over-voltage lockout")

        dev._write = _refuse
        dev.set_uuid(w.manager.registry.register(dev.fingerprint, friendly=dev.name))
        w.manager._active[dev.instance_id] = dev
        w.manager.request_devices([{
            "uuid": dev.uuid, "driver": dev.driver, "hardware_id": "SIM-PSU-0001",
            "friendly": dev.name, "options": {}, "rate_hz": None,
            "sink_values": {"enable": True, "voltage": 24}}])
        dlg = ConfigDialog(w.manager, dev.instance_id, w)
        buttons = {b.text(): b for b in dlg.findChildren(QPushButton)}
        buttons["Apply saved outputs…"].click()
        assert _process_until(qapp, lambda: not dlg._saved_status.isHidden())
        assert writes == ["voltage", "enable"]                  # enable still attempted
        assert "over-voltage lockout" in dlg._saved_status.text()
        assert "over-voltage lockout" in w.statusBar().currentMessage()
        assert not dlg._saved_card.isHidden()                   # voltage still pending
        assert [s for s, *_ in w.manager.saved_outputs(dev.instance_id)] == ["voltage"]
        buttons["Discard"].click()
        assert dlg._saved_card.isHidden()
        assert w.manager.saved_outputs(dev.instance_id) == []
        assert writes == ["voltage", "enable"]
        dlg.close()
    finally:
        w.close()


@pytest.mark.ui
def test_session_file_has_no_secret(qapp, make_window):
    """A secret device option (a cloud auth key) never reaches the session file the
    working autosave and named layouts are written with (SP-1)."""
    import os
    import tempfile
    from ferrodac.core.base import BaseDevice
    from ferrodac.core.device import Interface, Option

    class Account(BaseDevice):
        driver = "fake_secret_account"

        def __init__(self):
            super().__init__("acct:1", "Account", Interface(kind="sim"),
                             options=[Option("server", "Server", kind="text"),
                                      Option("key", "Key", kind="secret")],
                             hardware_id="ACCT-0001")

    w = make_window()
    try:
        dev = Account()
        w.manager.add_user_device(dev, user=False)
        assert _process_until(qapp, lambda: dev.status.value == "connected")
        w.manager.set_option(dev.instance_id, "server", "eu.example")
        w.manager.set_option(dev.instance_id, "key", "S3CRET")
        assert _process_until(qapp, lambda: dev.describe().options[1].value == "S3CRET")
        path = os.path.join(tempfile.mkdtemp(), "layouts", "Secret.json")
        w._write_session(path)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        assert "eu.example" in text                        # the device IS in the file
        assert "S3CRET" not in text
    finally:
        w.close()


def _meta_dev(iid="t:1", sn="SN-9"):
    from ferrodac.core.base import BaseDevice
    from ferrodac.core.device import Interface

    class Dev(BaseDevice):
        driver = "t"
        def __init__(self):
            super().__init__(iid, "Gauge", Interface(kind="sim"), hardware_id=sn)
        def _connect(self):
            pass
    return Dev()


@pytest.mark.ui
def test_device_meta_editor_saves_notes(qapp, tmp_path, make_window):
    """The notes/journal editor persists the operator's free-text setup note + journal
    fields to DeviceMeta (keyed by serial) and fires the records-refresh callback."""
    from ferrodac.ui.app import DeviceMetaDialog
    from ferrodac.core.devicemeta import DeviceMeta, device_key
    w = make_window()
    try:
        dev = _meta_dev()
        w.manager._active[dev.instance_id] = dev
        dm = DeviceMeta(str(tmp_path / "dm.json"))
        saved = []
        dlg = DeviceMetaDialog(w.manager, dev.instance_id, dm,
                               on_saved=lambda: saved.append(True), parent=w)
        dlg._notes.setPlainText("RGA mounted to UHV-CTS SN:12345")
        dlg._edits["asset_tag"].setText("LAB-007")
        dlg._save()
        rec = dm.get(device_key(dev.describe()))
        assert rec["notes"] == "RGA mounted to UHV-CTS SN:12345"
        assert rec["asset_tag"] == "LAB-007"
        assert saved == [True]                              # refresh callback fired
        dlg.deleteLater()
    finally:
        w.close()


@pytest.mark.ui
def test_device_meta_prompt_on_add(qapp, tmp_path, monkeypatch, make_window):
    """The on-add nudge: gated off → never; gated on → a NEW undescribed device prompts
    exactly once; an already-described device is marked seen but not nagged."""
    from ferrodac.core.devicemeta import DeviceMeta, device_key
    w = make_window()
    try:
        w._devmeta = DeviceMeta(str(tmp_path / "dm.json"))
        w._prompted_meta = set()
        monkeypatch.setattr(w, "_persist_prompted", lambda: None)
        opened = []
        monkeypatch.setattr(w, "_open_device_meta",
                            lambda iid, focus_notes=False: opened.append(iid))
        for d in w.manager.active_descriptors():            # ignore pre-existing devices
            w._prompted_meta.add(device_key(d))

        d1 = _meta_dev("t:1", "SN-1")
        w.manager._active[d1.instance_id] = d1
        w._maybe_prompt_device_meta()                       # gated OFF → nothing
        assert opened == []

        w._meta_prompt_on = True
        w._maybe_prompt_device_meta()                       # new + undescribed → prompt
        assert opened == ["t:1"]
        w._maybe_prompt_device_meta()                       # already prompted → no repeat
        assert opened == ["t:1"]

        d2 = _meta_dev("t:2", "SN-2")
        w.manager._active[d2.instance_id] = d2
        w._devmeta.set("SN-2", {"notes": "already described"})
        w._maybe_prompt_device_meta()                       # described → seen, not nagged
        assert opened == ["t:1"] and "SN-2" in w._prompted_meta
    finally:
        w.close()


@pytest.mark.ui
def test_backup_folder_dialog_browse_and_set(qapp):
    """The hub-backup folder picker lazy-loads the tree and SetProjectBackup is called
    with the chosen path on 'Use this folder'."""
    from ferrodac.ui.app import BackupFolderDialog

    class FakeClient:
        def __init__(self):
            self.set_args = None
        def list_folders(self, path=""):
            if path == "":
                return [{"name": "experiments", "path": "experiments", "project_id": "",
                         "project_name": "", "has_children": True}]
            return [{"name": "rga", "path": "experiments/rga", "project_id": "",
                     "project_name": "", "has_children": False}]
        def set_folder(self, pid, folder):
            self.set_args = (pid, folder)
            return {"ok": True, "claimed": False, "folder": folder,
                    "detail": "set", "last_backup": ""}

    client = FakeClient()
    dlg = BackupFolderDialog(client, "p1", "Proj")
    try:
        root = dlg._tree.invisibleRootItem()
        assert root.childCount() == 1                      # "experiments" from list_folders("")
        exp = root.child(0)
        exp.setExpanded(True)                              # lazy-load → "rga"
        assert exp.childCount() == 1 and "rga" in exp.child(0).text(0)
        dlg._tree.setCurrentItem(exp.child(0))
        assert dlg._selected == "experiments/rga"
        dlg._use()
        assert client.set_args == ("p1", "experiments/rga")
        assert "Backing up to" in dlg.result_detail
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_backup_project_action(qapp, tmp_path, monkeypatch, make_window):
    """File ▸ Back up project writes a self-contained zip of the active project's
    metadata to the chosen path."""
    import os
    import zipfile
    from qtpy.QtWidgets import QFileDialog
    w = make_window()
    try:
        p = w._project_mgr.active
        assert p is not None
        open(p.layout_path("overview"), "w").write('{"layout": {"panels": []}}')
        dest = str(tmp_path / "backup.zip")
        monkeypatch.setattr(QFileDialog, "getSaveFileName",
                            staticmethod(lambda *a, **k: (dest, "")))
        w._backup_project()
        _wait_tasks(w, qapp)                                # zip is written off-thread
        assert os.path.exists(dest)
        with zipfile.ZipFile(dest) as z:
            assert any(n.endswith("overview.json") for n in z.namelist())
    finally:
        w.close()


@pytest.mark.ui
def test_mainwindow_constructs_over_an_existing_store(qapp, tmp_path, make_window):
    """The SECOND-launch scenario: the app dir already holds a store with sources
    and device provenance. Regression (2026-07-09): startup crashed with
    AttributeError because the Dashboard's constructor walks _historic_sources()
    (per-source provenance resolution) before later init blocks ran — an empty
    fresh store never exercised that path, so the plain constructor test missed
    it. Every startup code path must survive pre-existing data."""
    import os

    import numpy as np

    from ferrodac.store import ZarrStore

    d = str(tmp_path / "prior")
    os.makedirs(d)
    st = ZarrStore(os.path.join(d, "store.zarr"))    # what a prior session left
    for i in range(3):
        st.add_source(f"dev{i}/ch", name=f"ch{i}", unit="mbar")
        st.append(f"dev{i}/ch", 1e6 + np.arange(50) * 0.1, np.ones(50), epoch="e0")
        st.put_device(f"dev{i}", {"name": f"Device {i}"})
    st.finalize_rollups("dev0/ch")
    del st                                           # release before the app reopens it

    w = make_window(app_dir=d)
    try:
        # the historic catalog resolves OFF the GUI thread now (the cold sweep
        # stalled startup for seconds on a lived-in store) → pump until it lands
        def hist():
            return {k: (ch, dev) for k, ch, dev, _u, _dt in w._historic_sources()}
        assert _process_until(qapp, lambda: "dev0/ch" in hist())
        assert hist()["dev0/ch"][1] == "Device 0"
    finally:
        _wait_tasks(w, qapp)
        w.close()
        qapp.processEvents()


@pytest.mark.ui
def test_sources_sinks_hide_offline_toggle(qapp, make_window):
    """The Sources + Sinks panels have a 'Hide offline' toggle (ON by default) that hides
    offline / historic ports; unticking it shows them again."""
    from ferrodac.ui.workspace import SinkPort, SourcePort
    from ferrodac.ui.docks import SourcesPanel, SinksPanel
    w = make_window()
    try:
        db = w.dashboard
        db._sources["dev/live"] = SourcePort(
            "dev/live", "Live", "float", "K", "Dev", "device", online=True)
        db._sources["dev/gone"] = SourcePort(
            "dev/gone", "Gone", "float", "K", "Dev", "device", online=False)
        db._sources["rec/hist"] = SourcePort(
            "rec/hist", "Hist", "float", "K", "Rec", "historic", online=False)
        db._sinks["dev:1#a"] = SinkPort(
            "dev:1#a", "A", "bool", "", "Dev", "device",
            device_id="dev:1", sink_id="a", online=True)
        db._sinks["dev:1#b"] = SinkPort(
            "dev:1#b", "B", "bool", "", "Dev", "device",
            device_id="dev:1", sink_id="b", online=False)

        sp = SourcesPanel(w.manager, db)
        assert set(sp._cards) == {"dev/live"}              # default: offline + historic hidden
        sp._hide_offline.setChecked(False)                 # show all
        assert {"dev/live", "dev/gone", "rec/hist"} <= set(sp._cards)
        sp._hide_offline.setChecked(True)
        assert set(sp._cards) == {"dev/live"}              # toggles back

        sk = SinksPanel(w.manager, db)
        assert "dev:1#a" in sk._cards and "dev:1#b" not in sk._cards   # offline sink hidden
        sk._hide_offline.setChecked(False)
        assert "dev:1#b" in sk._cards
        sp.deleteLater()
        sk.deleteLater()
    finally:
        w.close()


@pytest.mark.ui
def test_session_load_shows_no_transient_toplevel_windows(qapp, make_window):
    """A project load must never flash a top-level window per object. Regression:
    the Sources/Sinks/Events card rebuilds tore every visible card down with
    setParent(None)+deleteLater — Qt then re-shows a still-visible reparented-to-None
    widget as a REAL top-level window until the deferred delete lands, so every
    ports_changed rebuild popped one native window per card (the Windows popup spam).
    clear_layout now hides first; this asserts the whole load stays window-quiet."""
    import os
    import tempfile

    from qtpy.QtCore import QEvent, QObject
    from qtpy.QtWidgets import QWidget

    w = make_window()
    try:
        w.show()
        qapp.processEvents()

        # a small real layout: two charts + a slider, routed, saved, then reloaded
        pid1 = w.dashboard.add_panel("chart")
        w.dashboard.add_panel("chart")
        pid3 = w.dashboard.add_panel("slider")
        w.dashboard.set_route(f"ui/{pid3}", pid1, True)
        path = os.path.join(tempfile.mkdtemp(), "sess.json")
        w._write_session(path)
        _process_until(qapp, lambda: True)

        shown = []

        class Tracer(QObject):
            def eventFilter(self, obj, ev):  # noqa: N802
                if (ev.type() == QEvent.Show and isinstance(obj, QWidget)
                        and obj.isWindow() and obj is not w):
                    shown.append(type(obj).__name__)
                return False

        tracer = Tracer()
        qapp.installEventFilter(tracer)
        try:
            w.open_session(path)                  # rebuilds everything once…
            _process_until(qapp, lambda: False, timeout=0.5)
            w.open_session(path)                  # …and again over the existing layout
            _process_until(qapp, lambda: False, timeout=0.5)
        finally:
            qapp.removeEventFilter(tracer)
        assert shown == [], f"transient top-level windows during load: {shown}"
    finally:
        w.close()
        qapp.processEvents()


@pytest.mark.ui
def test_ports_changed_is_coalesced(qapp, make_window):
    """ports_changed fires ONCE per event-loop turn no matter how many mutations
    land in it (a load used to emit ~25×, each tearing down + rebuilding the
    Sources/Sinks docks), and a bulk import_layout flushes exactly one."""
    w = make_window()
    try:
        qapp.processEvents()
        hits = []
        w.dashboard.ports_changed.connect(lambda: hits.append(1))

        pid = w.dashboard.add_panel("chart")
        w.dashboard.add_panel("slider")
        w.dashboard.remove_panel(pid)
        assert hits == []                        # nothing yet — same turn
        _process_until(qapp, lambda: hits)
        assert len(hits) == 1                    # one coalesced emission

        hits.clear()
        w.dashboard.import_layout(
            {"panels": [{"id": "chart-9", "kind": "chart", "title": "C"}],
             "routes": {}})
        assert hits == []                        # frozen during the bulk import
        _process_until(qapp, lambda: hits)
        assert len(hits) == 1                    # one flush for the whole import
    finally:
        w.close()
        qapp.processEvents()


@pytest.mark.ui
def test_sources_panel_skips_rebuild_when_structure_unchanged(qapp, make_window):
    """A ports_changed with no STRUCTURAL change (e.g. a device flapping a sink-value
    readback fires active_changed → _rebuild_device_ports → ports_changed ~every 2 s)
    must NOT tear down and recreate the source cards — that was the Sources-list
    'flashing / empties then repopulates' bug."""
    from ferrodac.ui.workspace import SourcePort, SinkPort
    from ferrodac.ui.docks import SourcesPanel
    w = make_window()
    try:
        db = w.dashboard
        db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
        db._sinks["dev:1#s"] = SinkPort("dev:1#s", "S", "bool", "", "Dev", "device",
                                        device_id="dev:1", sink_id="s")
        sp = SourcesPanel(w.manager, db)
        sp._hide_offline.setChecked(False)
        card = sp._cards.get("dev/a")
        assert card is not None

        db.ports_changed.emit()                  # identical structure → no rebuild
        assert sp._cards.get("dev/a") is card    # SAME widget object (not recreated)

        # a real structural change (new source) DOES rebuild
        db._sources["dev/b"] = SourcePort("dev/b", "B", "float", "K", "Dev", "device")
        db.ports_changed.emit()
        assert "dev/b" in sp._cards
        assert sp._cards.get("dev/a") is not card   # rebuilt
    finally:
        w.close()
        qapp.processEvents()


@pytest.mark.ui
def test_rebuild_ports_isolates_bad_descriptor(qapp, make_window, monkeypatch, caplog):
    """One malformed descriptor (an ENUM sink whose params are bare strings, not
    Param) must not take every device's ports down with it: the port rebuild skips
    that device whole (no half-built ports), logs it once, and still builds the good
    one."""
    import logging
    from ferrodac.core.device import (DeviceDescriptor, Interface, Param, Sink,
                                      SinkKind, Source)
    good = DeviceDescriptor(
        instance_id="good:1", driver="t", name="Good", interface=Interface("sim"),
        sources=[Source("v", "Value", "V")],
        sinks=[Sink("sp", "SP", SinkKind.SETPOINT,
                    params=(Param("sp", "float", "V", 0.0, 5.0),))])
    bad = types.SimpleNamespace(
        uuid=None, instance_id="bad:1", name="Bad",
        sources=[Source("w", "W")],
        sinks=[types.SimpleNamespace(id="mode", name="Mode", kind=SinkKind.ENUM,
                                     params=("a",))])
    w = make_window()
    try:
        db = w.dashboard
        monkeypatch.setattr(w.manager, "active_descriptors", lambda: [bad, good])
        caplog.set_level(logging.ERROR, logger="ferrodac.workspace")
        db._rebuild_device_ports()                   # must not raise
        assert "good:1/v" in db._sources
        sp = db._sinks["good:1#sp"]
        assert sp.unit == "V" and (sp.smin, sp.smax) == (0.0, 5.0)
        assert "bad:1/w" not in db._sources          # the bad device is skipped whole
        assert not [k for k in db._sinks if k.startswith("bad:1")]
        db._rebuild_device_ports()                   # a repeat: same result, no new log
        assert "good:1/v" in db._sources
        logged = [r for r in caplog.records if r.name == "ferrodac.workspace"]
        assert len(logged) == 1 and "bad:1" in logged[0].getMessage()
    finally:
        w.close()
        qapp.processEvents()


def _detector_dialog(make_window, monkeypatch, delay, raises=()):
    """(window, dialog, calls) for the text-detection dialog's preview (AVD-7): an
    image panel showing a 200x100 frame, its dialog with Live off (each test drives
    its own requests), and a fake OCR engine that sleeps ``delay`` per read and
    records (thread, crop shape) in ``calls``. Each read first raises the next
    exception in ``raises``; once they are used up it reads "12.5"."""
    import threading
    import time

    from qtpy.QtGui import QImage

    from ferrodac.ui.docks import ImageConfigDialog
    from ferrodac.vision import detector as vdet
    from ferrodac.vision.ocr import OcrResult

    calls = []
    pending = list(raises)

    class SlowEngine:
        supports_detect = False

        def read(self, rgb, det, mode="line"):
            calls.append((threading.current_thread(), rgb.shape))
            time.sleep(delay)
            if pending:
                raise pending.pop(0)
            return OcrResult("12.5", 0.97)

    monkeypatch.setattr(vdet, "get_engine", lambda key: SlowEngine())
    w = make_window()
    pid = w.dashboard.add_panel("image")
    panel = w.dashboard.panel(pid)
    img = QImage(200, 100, QImage.Format.Format_RGB888)
    img.fill(0xFFFFFF)
    panel.add_source("cam/frame", None)
    panel.feed([types.SimpleNamespace(key="cam/frame", t=1.0, value=img, status=0)])
    dlg = ImageConfigDialog(w.dashboard, pid)
    dlg._live.setChecked(False)
    return w, dlg, calls


def _close_detector_dialog(w, dlg, qapp):
    dlg.close()                                  # stops the timers, drops the pool
    dlg.deleteLater()
    w.close()
    qapp.processEvents()


@pytest.mark.ui
def test_detector_preview_runs_off_gui_thread(qapp, make_window, monkeypatch):
    """The detector dialog's preview read (Test, Live, a drawn ROI) ran the OCR on the
    GUI thread, freezing the app 1-2 s per read. It now crops the ROI on the GUI
    thread and reads it in the dialog's own worker: the request returns at once and
    the result lands when the read finishes."""
    import threading
    import time

    w, dlg, calls = _detector_dialog(make_window, monkeypatch, delay=0.3)
    try:
        dlg.editor.set_current_roi((20, 10, 100, 50))
        t0 = time.perf_counter()
        dlg._request_preview()
        assert time.perf_counter() - t0 < 0.05       # the 0.3 s read is not waited on
        assert "12.5" not in dlg._result.text()
        assert _process_until(qapp, lambda: "12.5" in dlg._result.text())
        assert "conf 0.97" in dlg._result.text()
        ((thread, shape),) = calls
        assert thread is not threading.main_thread()
        assert thread.name.startswith("fd-ocr-preview")
        assert shape == (50, 100, 3)                 # only the ROI crosses threads
    finally:
        _close_detector_dialog(w, dlg, qapp)


@pytest.mark.ui
def test_detector_preview_skips_when_busy(qapp, make_window, monkeypatch):
    """A request while a preview read is in flight starts no second read: it marks
    the preview dirty, and ONE more read follows when the running one lands."""
    import time

    w, dlg, calls = _detector_dialog(make_window, monkeypatch, delay=0.3)
    try:
        dlg.editor.set_current_roi((20, 10, 100, 50))
        dlg._request_preview()
        assert _process_until(qapp, lambda: len(calls) == 1)
        dlg._request_preview()
        dlg._request_preview()
        assert len(calls) == 1                       # one read in flight at most
        assert _process_until(qapp, lambda: len(calls) == 2)
        deadline = time.time() + 0.8                 # the dirty re-read lands ...
        while time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert len(calls) == 2                       # ... and nothing more follows
        assert dlg._preview_fut is None and not dlg._preview_dirty
    finally:
        _close_detector_dialog(w, dlg, qapp)


@pytest.mark.ui
def test_detector_preview_failure_shows_reason(qapp, make_window, monkeypatch):
    """A preview read that raises shows "preview failed: <message>", or the
    exception's type name when its message is empty (it rendered as a bare
    "preview failed: "), and frees the single-flight slot: the next request
    reads again."""
    w, dlg, calls = _detector_dialog(make_window, monkeypatch, delay=0.0,
                                     raises=[RuntimeError("boom"), RuntimeError()])
    try:
        dlg.editor.set_current_roi((20, 10, 100, 50))
        dlg._request_preview()
        assert _process_until(qapp, lambda: "preview failed" in dlg._result.text())
        assert "preview failed: boom" in dlg._result.text()
        assert dlg._preview_fut is None
        dlg._result.setText("")
        dlg._request_preview()                       # not wedged by the failure
        assert _process_until(qapp, lambda: "preview failed" in dlg._result.text())
        assert "preview failed: RuntimeError" in dlg._result.text()
        assert dlg._preview_fut is None
        dlg._request_preview()                       # a good read still lands
        assert _process_until(qapp, lambda: "12.5" in dlg._result.text())
        assert len(calls) == 3 and dlg._preview_fut is None
    finally:
        _close_detector_dialog(w, dlg, qapp)


@pytest.mark.ui
def test_detector_preview_roi_debounced(qapp, make_window, monkeypatch):
    """A burst of ROI changes (redrawing the box) gives one preview read, 250 ms
    after the last change, instead of one read per change."""
    import time

    w, dlg, calls = _detector_dialog(make_window, monkeypatch, delay=0.02)
    try:
        dlg.editor.set_current_roi((20, 10, 100, 50))
        for _ in range(5):
            dlg.editor.roi_changed.emit()
        deadline = time.time() + 0.1
        while time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        assert calls == []                           # still settling
        assert _process_until(qapp, lambda: len(calls) == 1)
        deadline = time.time() + 0.5
        while time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert len(calls) == 1
    finally:
        _close_detector_dialog(w, dlg, qapp)
