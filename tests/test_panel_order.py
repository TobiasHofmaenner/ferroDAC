"""The channels' order in a panel and this bench's view of it (DESIGN §8.5.2, §8.5.9;
PR 15, Q-A4, Q-A8).

Bars, 7-seg readouts and a chart's curves and legend come in the order their
channels were routed to the panel. A layout file keeps that order in a top-level
``panel_order`` key beside ``layout``, where no content comparison on any version
looks: it is written with every content write and compared by nothing. A 1.4.2 bench
drops it; this bench keeps its order (its arrangement store remembers it per layout)
and puts the entry back with its next content write. A panel whose order this bench
never knew gets no entry. A chart's Y zoom and a waterfall's colour range are this
bench's, per layout, in its arrangement store; never in a layout file.

The alternation test runs one layout file through turns of a 1.4.2 bench (its
autosave, as 1.4.2 writes: the whole session, without the keys it does not know)
and a 1.4.3 bench (content edits), against an upgraded and a fresh 1.4.3 bench.
"""

import copy
import json
import os

import pytest

from ferrodac.core import arrangement as A
from ferrodac.core import panelorder as PO


# -- core.panelorder (Qt-free) ---------------------------------------------------------

def test_an_entry_is_a_list_of_keys_or_it_is_kept_as_found():
    assert PO.entry(["b", "a", "b"]) == ["b", "a"]              # each key once
    assert PO.entry([]) == []
    for bad in ({"keys": ["a"]}, ["a", 1], ["a", ""], "a", None, ["x" * 513]):
        assert PO.entry(bad) is None


def test_fit_insert_and_arrange_follow_the_order():
    assert PO.fit(["c", "a", "gone"], ["a", "b", "c"]) == ["c", "a", "b"]
    assert PO.insert_at(["c", "a"], "b", ["c", "b", "a"]) == 1
    assert PO.insert_at(["c", "a"], "z", ["c", "b", "a"]) == 2     # not named: at the end
    assert PO.insert_at([], "a", ["a"]) == 0
    assert PO.insert_at(["x", "a"], "c", ["c", "a"]) == 1          # before a, after x
    assert PO.arranged(["a", "x", "b"], ["b", "a"]) == ["b", "a", "x"]


def test_a_write_keeps_the_files_entries_of_panels_this_bench_does_not_decide():
    layout = {"panels": [{"id": "bars-1", "kind": "bars"}, {"id": "chart-2", "kind": "chart"},
                         {"id": "numeric-3", "kind": "numeric"}]}
    data = {"layout": {"panels": [*layout["panels"], {"id": "gone-9", "kind": "bars"}]},
            "panel_order": {"bars-1": ["x", "y"], "chart-2": ["p", "q"],
                            "numeric-3": ["m", "n"], "gone-9": ["a", "b"],
                            "stray-7": ["c", "d"]}}
    out = PO.merged(data, layout, {"bars-1": ["y", "x"]}, owned={"bars-1", "numeric-3"})
    # ours replaces, one it decided has none (fewer than two channels), a colleague's
    # it never knew stays, a panel no longer in the layout takes its entry with it,
    # and a key of no panel either layout has (a later version's, a hand edit) stays
    assert out == {"bars-1": ["y", "x"], "chart-2": ["p", "q"], "stray-7": ["c", "d"]}
    assert PO.merged(None, layout, {}, set()) == {}


@pytest.mark.parametrize("theirs", [["a", "b"], "v2", None,
                                    {"format": 2, "panels": {"bars-1": ["b", "a"]}}])
@pytest.mark.parametrize("mine", [{}, {"bars-1": ["y", "x"]}])
def test_a_panel_order_in_a_form_this_build_does_not_read_is_never_stripped(theirs, mine):
    """§8.5.9 point 6: 1.4.3 is not the bench that strips a later version's data. A
    ``panel_order`` that is not an object stays exactly as found through a content
    write and a solo write, also when this bench has entries of its own (it writes
    none over it); an object whose keys are not panels of either layout keeps them
    beside this bench's entries."""
    layout = {"panels": [{"id": "bars-1", "kind": "bars"}]}
    data = {"version": 1, "devices": [], "layout": layout, "dock": {},
            "panel_order": copy.deepcopy(theirs)}
    order = PO.merged(data, layout, mine, set(mine))
    session = {"version": 1, "devices": [], "layout": layout, "dock": {}}
    for out in (A.content_write(data, layout, None, order=order),
                A.solo_write(data, session, None, order=order)):
        if isinstance(theirs, dict):
            assert out["panel_order"] == {**theirs, **mine}
        else:
            assert "panel_order" in out and out["panel_order"] == theirs


def test_put_places_the_key_before_the_arrangement():
    out = PO.put({"version": 1, "arrangement": {"format": 1}, "dock": {}}, {"b": ["1", "2"]})
    assert list(out)[-2:] == ["panel_order", "arrangement"]
    assert "panel_order" not in PO.put(dict(out), {})
    assert PO.put(dict(out), None)["panel_order"] == {"b": ["1", "2"]}


def test_a_sessions_memory_holds_each_readable_entry_with_its_panels_kind():
    data = {"layout": {"panels": [{"id": "bars-1", "kind": "bars"}]},
            "panel_order": {"bars-1": ["b", "a"], "chart-9": ["x", "y"], "bad": 5}}
    assert PO.memory_of(data) == {"bars-1": ("bars", ["b", "a"])}
    assert PO.memory_of(None) == {} and PO.memory_of({"panel_order": []}) == {}


# -- the dashboard ---------------------------------------------------------------------

def _dash(qapp, historic=None):
    pytest.importorskip("qtpy")
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    area = WorkspaceArea()
    area.resize(900, 600)
    area.show()
    dash = Dashboard(area, engine, DeviceManager([], engine=engine, registry=None),
                     historic_sources=historic)
    return dash, area


def _sliders(dash, *names):
    return [f"ui/{dash.add_panel('slider', title=n)}" for n in names]


def _order(dash, pid):
    return dash.panel(pid).source_order()


@pytest.mark.ui
def test_a_channel_that_appears_after_the_import_goes_to_its_place(qapp):
    """A route kept as intent (the channel's device or recording is not there yet)
    binds when the channel appears; it then goes to its place in the panel's order,
    not to the end (it did in 1.4.2's routing order)."""
    rec = []
    dash, area = _dash(qapp, historic=lambda: list(rec))
    try:
        k = ["dev/a", "dev/b", "dev/c"]
        layout = {"panels": [{"id": "bars-1", "kind": "bars", "title": "B"},
                             {"id": "chart-2", "kind": "chart", "title": "C"}],
                  "routes": {key: ["bars-1", "chart-2"] for key in k}}
        order = {"bars-1": ["dev/c", "dev/a", "dev/b"], "chart-2": ["dev/b", "dev/c", "dev/a"]}
        rec[:] = [("dev/a", "a", "dev", "", "float"), ("dev/c", "c", "dev", "", "float")]
        dash.import_layout(layout, order=order)
        assert _order(dash, "bars-1") == ["dev/c", "dev/a"]
        assert _order(dash, "chart-2") == ["dev/c", "dev/a"]
        rec.append(("dev/b", "b", "dev", "", "float"))     # its recording appears
        dash.refresh_ports()
        assert _order(dash, "bars-1") == ["dev/c", "dev/a", "dev/b"]
        assert _order(dash, "chart-2") == ["dev/b", "dev/c", "dev/a"]
        legend = [label.text for _, label in dash.panel("chart-2")._legend.items]
        assert [t.split(" · ")[0] for t in legend] == ["b", "c", "a"]
    finally:
        area.close()


@pytest.mark.ui
def test_a_panel_whose_order_this_bench_never_knew_gets_no_entry(qapp):
    """An import without an entry shows the routing order and gives the panel no
    entry, so the next write does not spread an accident as somebody's choice; a
    channel the user routes here makes its order this bench's own."""
    dash, area = _dash(qapp)
    try:
        layout = {"panels": [{"id": "bars-1", "kind": "bars", "title": "B"},
                             {"id": "slider-2", "kind": "slider", "title": "S1"},
                             {"id": "slider-3", "kind": "slider", "title": "S2"},
                             {"id": "slider-4", "kind": "slider", "title": "S3"}],
                  "routes": {"ui/slider-2": ["bars-1"], "ui/slider-3": ["bars-1"]}}
        dash.import_layout(layout)
        assert _order(dash, "bars-1") == ["ui/slider-2", "ui/slider-3"]
        assert dash.export_panel_order() == {} and dash.order_owned() == set()
        dash.set_route("ui/slider-4", "bars-1", True)     # the user routes one more
        assert dash.export_panel_order() == {
            "bars-1": ["ui/slider-2", "ui/slider-3", "ui/slider-4"]}
        dash.import_layout(layout, memory={"bars-1": ("chart", ["ui/slider-3",
                                                                "ui/slider-2"])})
        assert _order(dash, "bars-1") == ["ui/slider-2", "ui/slider-3"]   # another kind
        dash.import_layout(layout, memory={"bars-1": ("bars", ["ui/slider-3",
                                                               "ui/slider-2"])})
        assert _order(dash, "bars-1") == ["ui/slider-3", "ui/slider-2"]   # remembered
        assert dash.export_panel_order() == {"bars-1": ["ui/slider-3", "ui/slider-2"]}
    finally:
        area.close()


@pytest.mark.ui
def test_entries_this_build_does_not_apply_are_written_back_as_found(qapp):
    """An entry of a panel of a kind this build does not know, of a kind it does not
    order, or in a form it cannot read (a later version's) is kept and exported
    as found; an entry of a panel no longer in the layout is not."""
    dash, area = _dash(qapp)
    try:
        layout = {"panels": [{"id": "bars-1", "kind": "bars", "title": "B"},
                             {"id": "gauge-2", "kind": "gauge", "title": "G"},
                             {"id": "x-3", "kind": "a_later_panel", "title": "X"}]}
        later = {"keys": ["a"], "hidden": ["b"]}
        order = {"bars-1": later, "gauge-2": ["a", "b"], "x-3": ["c", "d"],
                 "gone-4": ["e", "f"]}
        dash.import_layout(layout, order=order)
        assert dash.export_panel_order() == {"bars-1": later, "gauge-2": ["a", "b"],
                                             "x-3": ["c", "d"]}
        assert dash.order_owned() == {"bars-1", "gauge-2", "x-3"}
        s1, s2 = _sliders(dash, "S1", "S2")
        dash.set_route(s2, "bars-1", True)                # the user routes here: ours
        dash.set_route(s1, "bars-1", True)
        assert dash.export_panel_order()["bars-1"] == [s2, s1]
    finally:
        area.close()


@pytest.mark.ui
def test_a_relabelled_channel_keeps_its_place(qapp):
    """A channel renamed in Sources is dropped and added again on each display (its
    legend takes the new name). 1.4.2 put it at the end of the panel then."""
    dash, area = _dash(qapp)
    try:
        chart, bars = dash.add_panel("chart"), dash.add_panel("bars")
        s1, s2, s3 = _sliders(dash, "S1", "S2", "S3")
        for k in (s1, s2, s3):
            for sink in (chart, bars):
                dash.set_route(k, sink, True, push=False)
        dash.set_display_name(s1, "First")
        assert _order(dash, chart) == [s1, s2, s3] and _order(dash, bars) == [s1, s2, s3]
        legend = [label.text for _, label in dash.panel(chart)._legend.items]
        assert legend[0].endswith("First")
    finally:
        area.close()


@pytest.mark.ui
def test_a_y_zoom_waits_for_its_log_mode_and_a_new_slice_fits_again(qapp):
    """A Y zoom this bench kept is in the units of the log mode it was made in: it
    is applied once the chart's axis is in that mode (a channel's unit sets it when
    the channel arrives), and a new slice (park, scrub, back to live) fits Y again,
    as before."""
    pytest.importorskip("qtpy")
    from ferrodac.ui.panels import ChartPanel
    ch = ChartPanel()
    try:
        ch.resize(400, 300)
        ch.show()
        ch.set_view_state({"y": [10.0, 20.0], "logy": False})
        assert ch._pi.vb.autoRangeEnabled()[1]               # (log by default): waits
        assert ch.view_state() == {"y": [10.0, 20.0], "logy": False}
        ch.apply_config({"logy": False})                     # the axis turns linear
        lo, hi = ch._pi.vb.viewRange()[1]
        assert (round(lo, 3), round(hi, 3)) == (10.0, 20.0)
        assert ch.view_state() == {"y": [lo, hi], "logy": False}
        ch.clear_history()
        assert ch.view_state() is None
        ch.set_view_state({"y": [1.0, 0.5], "logy": False})  # not a range: ignored
        ch.set_view_state({"y": "x"})
        assert ch.view_state() is None
    finally:
        ch.close()
        ch.deleteLater()


@pytest.mark.ui
def test_a_file_entry_this_bench_saw_gives_way_to_its_newer_order(qapp):
    """A re-route is not a content change, so the layout file keeps its old entry
    until the next content write (Q-A8). At an import, a file entry still equal to
    the one this bench last read or wrote (``seen``) has not changed since: this
    bench's own order, which is newer, wins. One that differs is a colleague's
    newer order and wins."""
    dash, area = _dash(qapp)
    try:
        layout = {"panels": [{"id": "bars-1", "kind": "bars", "title": "B"},
                             {"id": "slider-2", "kind": "slider", "title": "S1"},
                             {"id": "slider-3", "kind": "slider", "title": "S2"},
                             {"id": "slider-4", "kind": "slider", "title": "S3"}],
                  "routes": {f"ui/slider-{i}": ["bars-1"] for i in (2, 3, 4)}}
        s1, s2, s3 = "ui/slider-2", "ui/slider-3", "ui/slider-4"
        filed, mine = [s3, s1, s2], [s1, s2, s3]
        order = {"bars-1": filed}
        dash.import_layout(layout, order=order, memory={"bars-1": ("bars", mine)},
                           seen={"bars-1": ("bars", filed)})
        assert _order(dash, "bars-1") == mine                 # the file has not changed
        dash.import_layout(layout, order=order, memory={"bars-1": ("bars", mine)},
                           seen={"bars-1": ("bars", [s2, s3, s1])})
        assert _order(dash, "bars-1") == filed                # a colleague changed it
        dash.import_layout(layout, order=order, memory={"bars-1": ("bars", mine)})
        assert _order(dash, "bars-1") == filed                # never seen: the file's
        dash.import_layout(layout, order=order, memory={"bars-1": ("chart", mine)},
                           seen={"bars-1": ("bars", filed)})
        assert _order(dash, "bars-1") == filed                # another kind
    finally:
        area.close()


@pytest.mark.ui
def test_a_panel_that_cannot_show_its_order_does_not_fail_the_import(qapp, monkeypatch):
    """The order is a display detail: a panel whose order cannot be shown after the
    routes (an error inside the plot library) is logged and named as a restore
    problem, and the layout is imported (a failed import would keep the file aside
    and report the whole layout as failed)."""
    from ferrodac.ui.panels import BarsPanel
    calls = []
    real = BarsPanel.set_source_order

    def flaky(self, keys):
        calls.append(list(keys))
        if len(calls) == 2:                               # the one after the routes
            raise RuntimeError("the plot library failed")
        real(self, keys)
    monkeypatch.setattr(BarsPanel, "set_source_order", flaky)
    dash, area = _dash(qapp)
    try:
        layout = {"panels": [{"id": "bars-1", "kind": "bars", "title": "B"},
                             {"id": "slider-2", "kind": "slider", "title": "S1"},
                             {"id": "slider-3", "kind": "slider", "title": "S2"}],
                  "routes": {"ui/slider-2": ["bars-1"], "ui/slider-3": ["bars-1"]}}
        dash.import_layout(layout, order={"bars-1": ["ui/slider-3", "ui/slider-2"]})
        assert len(calls) == 2
        assert any("order of its channels" in t for t in dash.restore_problems())
        assert dash.export_layout()["routes"] == {"ui/slider-2": ["bars-1"],
                                                  "ui/slider-3": ["bars-1"]}
    finally:
        area.close()


@pytest.mark.ui
def test_a_y_range_set_in_the_menu_is_kept_and_a_time_pan_keeps_a_waiting_zoom(qapp):
    """The right-click menu's Y axis entries set Y without pyqtgraph's manual-range
    signal: they too tell the dashboard, so the range is saved at once, not only at
    the next autosave. A kept Y zoom still waiting for its log mode is not dropped by
    a pan or wheel along time, only by a gesture that sets Y ('A' here)."""
    pytest.importorskip("qtpy")
    from ferrodac.ui.panels import ChartPanel
    ch = ChartPanel()
    told = []
    ch.on_view_changed = lambda: told.append(ch.view_state())
    try:
        ch.resize(400, 300)
        ch.show()
        ch.apply_config({"logy": False})
        vb = ch._pi.vb
        y = vb.menu.ctrl[1]
        y.minText.setText("2")
        y.maxText.setText("5")
        y.maxText.editingFinished.emit()                  # typed in, Enter
        assert told and told[-1] == {"y": [2.0, 5.0], "logy": False}
        y.autoRadio.click()                               # Auto: Y fits itself again
        assert told[-1] is None
        ch.set_view_state({"y": [-9.0, -6.0], "logy": True})   # waits for log mode
        x0, x1 = vb.viewRange()[0]
        vb.setXRange(x0 + 1.0, x1 + 1.0, padding=0)       # a pan along time
        vb.sigRangeChangedManually.emit([True, False])
        assert ch.view_state() == {"y": [-9.0, -6.0], "logy": True}
        ch._pi.autoBtn.clicked.emit(ch._pi.autoBtn)       # 'A': the user's fit wins
        assert ch.view_state() is None
    finally:
        ch.close()
        ch.deleteLater()


# -- the app ---------------------------------------------------------------------------

S = ["ui/slider-4", "ui/slider-5", "ui/slider-6"]
LAYOUT = {"panels": [{"id": "bars-1", "kind": "bars", "title": "Bars"},
                     {"id": "numeric-2", "kind": "numeric", "title": "Readouts"},
                     {"id": "chart-3", "kind": "chart", "title": "Pressure"},
                     {"id": "slider-4", "kind": "slider", "title": "S1"},
                     {"id": "slider-5", "kind": "slider", "title": "S2"},
                     {"id": "slider-6", "kind": "slider", "title": "S3"}],
          "detectors": [], "processors": [],
          "routes": {k: ["bars-1", "chart-3", "numeric-2"] for k in S},
          "default_sink": "chart-3"}
ORDER = {"bars-1": [S[2], S[0], S[1]], "chart-3": [S[2], S[1], S[0]],
         "numeric-2": [S[1], S[2], S[0]]}


def _bench_helpers():
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from tests import test_arrangement_shared as T
    return T


def _shown_order(w):
    d = w.dashboard
    return {pid: d.panel(pid).source_order() for pid in ORDER}


def _legend(w, pid="chart-3"):
    return [label.text for _, label in w.dashboard.panel(pid)._legend.items]


def _file(T, order=ORDER, key=None, title="Pressure", **extra):
    layout = copy.deepcopy(LAYOUT)
    layout["panels"][2]["title"] = title
    data = T._file(layout, key=key, **extra)
    if order is not None:
        data["panel_order"] = copy.deepcopy(order)
    return data


def _as_142_writes(data, w, title=None, blob=None):
    """What a 1.4.2 bench's autosave writes for this layout: its whole session
    (_session_data) — the layout (a content edit when ``title`` is given), its
    devices, window and blob (``blob``: its own arrangement's; default this bench's)
    — and nothing it does not know: no ``panel_order``, no ``arrangement``."""
    layout = copy.deepcopy(data["layout"])
    if title is not None:
        layout["panels"][2]["title"] = title
    return {"version": 1, "devices": [{"uuid": "dev-142", "driver": "fake_psu"}],
            "layout": layout,
            "dock": {"geometry": "GEO-142", "window": "WIN-142",
                     "workspace": blob or w._b64(w.workspace.saveState())}}


def _reopen(qapp, T, w) -> str:
    """Open another project and come back (a project switch: this bench's working
    session is written first, the layout opened again). Returns what the status bar
    says about the layout then (the switch shows the open's notice)."""
    home = [q.id for q in w._project_mgr.projects() if q.id != T.PID][0]
    w._switch_project(home)
    w.statusBar().clearMessage()
    w._switch_project(T.PID)
    T._pump(qapp, timeout=0.05)
    msg = w.statusBar().currentMessage()
    return msg.split(" — ", 1)[1] if " — " in msg else ""


def _kept_aside(p):
    folder = os.path.dirname(p.path)
    found = []
    for _root, _dirs, files in os.walk(folder):
        found += [f for f in files if "restore-failed" in f or "working-" in f
                  or f.startswith("working.json.")]
    return found


@pytest.mark.ui
def test_a_layout_file_without_panel_order_keeps_this_benchs_order(
        qapp, make_window, tmp_path):
    """A 1.4.2 bench rewrote the file without ``panel_order`` (and without the
    arrangement): nothing compares the order, so no notice and no kept-aside copy
    follow; this bench shows the order it knew, and its next content write puts the
    entries back (§8.5.9 point 4)."""
    T = _bench_helpers()
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T)})
    assert _shown_order(w) == ORDER and _legend(w) == ["S3", "S2", "S1"]
    on_disk = T._read(p.layout_path("Main"))
    hub.put({"Main": _as_142_writes(on_disk, w)})        # its autosave, no edit
    assert _reopen(qapp, T, w) == ""
    assert _shown_order(w) == ORDER and _legend(w) == ["S3", "S2", "S1"]
    assert _kept_aside(p) == []
    hub.put({"Main": _as_142_writes(T._read(p.layout_path("Main")), w, title="Edited")})
    assert "changed on another bench" in _reopen(qapp, T, w)   # its content edit
    assert [pp.title for pp in w.dashboard.panels()][2] == "Edited"
    assert _shown_order(w) == ORDER and _kept_aside(p) == []
    T._rename(w, "Pressure 2", pid="chart-3")
    T._autosave(w)
    back = T._read(p.layout_path("Main"))
    assert back["panel_order"] == ORDER
    assert json.loads(hub.record["layouts"]["Main"])["panel_order"] == ORDER


@pytest.mark.ui
def test_a_fresh_bench_gives_a_routing_order_no_entry(qapp, make_window, tmp_path):
    """A bench that opens a file without ``panel_order`` for the first time shows the
    routing order and writes no entry with its content edits; a channel the user
    routes here gives that panel one."""
    T = _bench_helpers()
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T, order=None)})
    assert _shown_order(w) == {pid: S for pid in ORDER}
    T._rename(w, "Renamed", pid="chart-3")
    T._autosave(w)
    assert "panel_order" not in T._read(p.layout_path("Main"))
    w.dashboard.set_route(S[1], "bars-1", False)          # the user re-routes S2:
    w.dashboard.set_route(S[1], "bars-1", True)           # it goes to the end
    T._autosave(w)                                        # the same routes: no
    assert "panel_order" not in T._read(p.layout_path("Main"))   # content change
    T._rename(w, "Renamed again", pid="chart-3")          # it waits for one (Q-A8)
    T._autosave(w)
    assert T._read(p.layout_path("Main"))["panel_order"] == {"bars-1": [S[0], S[2], S[1]]}


@pytest.mark.ui
def test_a_content_write_keeps_an_order_a_colleague_wrote_since(
        qapp, make_window, tmp_path):
    """A colleague's order reached the file while this bench had the layout open
    (content shows at the next open, decision 5). This bench's content write keeps
    it for the panels whose order this bench does not know."""
    T = _bench_helpers()
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T, order=None)})
    theirs = _file(T, order={"chart-3": [S[1], S[0], S[2]]})
    hub.put({"Main": theirs})                             # arrives while open
    T._rename(w, "Mine", pid="numeric-2")
    T._autosave(w)
    assert T._read(p.layout_path("Main"))["panel_order"] == {"chart-3": [S[1], S[0], S[2]]}


@pytest.mark.ui
def test_working_json_a_new_layout_and_a_solo_layout_carry_the_order(
        qapp, make_window, tmp_path):
    """The order is written with this bench's session (working.json), into a layout
    made here (File ▸ Add Layout) and into a solo project's layout; it survives a
    restart."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w = T._bench(qapp, make_window, app_dir)
    p = w._project_mgr.active
    path = p.layout_path("Main")
    os.makedirs(p.layouts_dir, exist_ok=True)
    T._write(path, _file(T))
    w._open_layout(path)
    assert _shown_order(w) == ORDER
    T._rename(w, "Solo edit", pid="chart-3")
    T._autosave(w)
    assert T._read(path)["panel_order"] == ORDER
    assert T._read(p.working_path)["panel_order"] == ORDER
    w._write_session(p.layout_path("Copy"))               # (File ▸ Add Layout's write)
    assert T._read(p.layout_path("Copy"))["panel_order"] == ORDER
    w.close()
    w2 = T._bench(qapp, make_window, app_dir)
    assert _shown_order(w2) == ORDER and _legend(w2) == ["S3", "S2", "S1"]


@pytest.mark.ui
@pytest.mark.parametrize("bench", ["upgraded", "fresh"])
def test_alternating_with_a_142_bench_changes_nothing_on_this_bench(
        qapp, make_window, tmp_path, bench):
    """One file, written by turns by a 1.4.2 bench (any autosave: 1.4.2 rewrites the
    whole file with its own blob, window and devices, and drops the keys it does not
    know) and this 1.4.3 bench (content edits), ten times (§8.5.9 "Alternation").
    This bench is run upgraded (its working.json is 1.4.2's) and fresh (it never had
    the project); it opens the layout again by a project switch and by File ▸ Open
    in turn. On this bench the arrangement on screen, a dragged legend and the bar,
    readout and legend order never change; after each of its content writes the file
    holds the order and the arrangement key again, with the blob it was shared with,
    and nothing inside ``layout`` that a 1.4.2 bench would drop; no copy is kept
    aside and no notice is shown."""
    T = _bench_helpers()
    tree = {"format": 1, "areas": {"top": {"size": 1.0, "node": {
        "split": "h", "sizes": [0.2, 0.3, 0.5],
        "items": [{"panel": "bars-1"}, {"panel": "numeric-2"},
                  {"tabs": ["chart-3", "slider-4", "slider-5", "slider-6"],
                   "current": "chart-3"}]}}},
        "groups": {}, "legends": {"chart-3": [0.1, 0.9]}}
    key = T._key(tree)
    first = _file(T, key=key, dock={"workspace": "SHARED-BLOB"})
    hub = T._Hub()
    w = T._bench(qapp, make_window, tmp_path / "A", hub)
    hub.put({"Main": first})
    if bench == "upgraded":                  # this bench's session, as 1.4.2 wrote it
        p0 = w._project_mgr.get(T.PID)
        T._write(p0.working_path, {**_as_142_writes(first, w), "devices": [],
                                   "active_layout": "Main"})
    w._switch_project(T.PID)
    T._pump(qapp, timeout=0.2)
    p = w._project_mgr.active
    path = p.layout_path("Main")
    shown = w._arranger.tree()
    assert A.legends_of(shown) == {"chart-3": [0.1, 0.9]}
    assert _shown_order(w) == ORDER
    # the 1.4.2 bench arranges the layout its own way: its blob is of another tree,
    # so a bench that took the file's blob over the shared key (rule 3) would show it
    theirs = copy.deepcopy(tree)
    theirs["areas"]["top"]["node"]["sizes"] = [0.5, 0.25, 0.25]
    del theirs["legends"]
    w._arranger.apply(theirs)
    w._arranger.first_pass()
    blob142 = w._b64(w.workspace.saveState())
    w._arranger.apply(shown)
    w._arranger.first_pass()
    assert A.diff(w._arranger.tree(), shown) == []
    rows = w._arranger.panel_rows()
    assert A.diff(A.fit(A.tree_from_session({"dock": {"workspace": blob142}})[0], rows),
                  shown)
    for i in range(10):
        hub.put({"Main": _as_142_writes(T._read(path), w, blob=blob142)})  # its autosave
        assert "panel_order" not in T._read(path) and "arrangement" not in T._read(path)
        if i % 2:
            w.statusBar().clearMessage()
            w._open_layout(path)                                # File ▸ Open
            notice = w.statusBar().currentMessage()
            assert "changed" not in notice and "kept" not in notice, (i, notice)
        else:
            assert _reopen(qapp, T, w) == "", i                 # a project switch
        assert A.diff(w._arranger.tree(), shown) == [], i
        assert A.legends_of(w._arranger.tree()) == {"chart-3": [0.1, 0.9]}
        assert _shown_order(w) == ORDER, i
        assert _legend(w) == ["S3", "S2", "S1"], i
        T._rename(w, f"Edited on 1.4.3 #{i}", pid="numeric-2")
        T._autosave(w)
        back = T._read(path)
        assert back["panel_order"] == ORDER, i
        assert back["arrangement"] == key, i
        assert back["dock"]["workspace"] == "SHARED-BLOB", i
        assert "panel_order" not in json.dumps(back["layout"])
        assert set(back) <= {"version", "devices", "layout", "dock", "panel_order",
                             "arrangement"}
        assert _kept_aside(p) == [], i


# -- the legend's place (the arrangement) and this bench's view (PR 15, Q-A4) ----------

def _drag_legend(qapp, w, chart, dx, dy):
    from tests.test_layout_fidelity import _drag_legend as drag
    drag(qapp, w, chart, dx, dy)


@pytest.mark.ui
def test_a_dragged_legend_stays_on_this_bench_until_a_new_layout_shares_it(
        qapp, make_window, tmp_path):
    """In a project with colleagues a legend dragged aside is this bench's
    arrangement (``local``, the chip's diff): the shared file is not written and
    nothing is published; reopening the layout keeps it. A layout made from this
    dashboard (File ▸ Add Layout) carries it in its shared arrangement."""
    T = _bench_helpers()
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T)})
    path = p.layout_path("Main")
    raw = open(path, "rb").read()
    sent = len(hub.published[w])
    ch = w.dashboard.panel("chart-3")
    w.dashboard._area_for("chart-3")._docks[ch].raise_()
    T._pump(qapp, timeout=0.1)
    _drag_legend(qapp, w, ch, -120, 90)
    place = ch.legend_place()
    assert place is not None
    w._save_arrangement()                             # (the gesture's save, at once)
    store = w._arrangement_store()
    assert A.legends_of(store.local("Main")) == {"chart-3": place}
    assert A.diff(store.shared_info("Main")["tree"], store.local("Main"))
    assert open(path, "rb").read() == raw and len(hub.published[w]) == sent
    _reopen(qapp, T, w)
    assert w.dashboard.panel("chart-3").legend_place() == place
    w._add_layout_now(p.id, "Mine", p.layout_path("Mine"), existed=False)
    key = T._read(p.layout_path("Mine"))["arrangement"]
    assert key["legends"] == {"chart-3": place}
    assert T._read(p.layout_path("Mine"))["panel_order"] == ORDER


@pytest.mark.ui
def test_a_fresh_bench_shows_the_legend_where_the_shared_arrangement_has_it(
        qapp, make_window, tmp_path):
    """The legend's place is part of the shared arrangement: a bench that opens the
    layout for the first time shows it there, at its own plot size."""
    T = _bench_helpers()
    tree = A.fit(None, A.panel_rows_of(LAYOUT))
    A.set_legend(tree, "chart-3", [0.05, 0.95])
    w, _hub, _p = T._hub_bench(qapp, make_window, tmp_path,
                               {"Main": _file(T, key=T._key(tree))})
    ch = w.dashboard.panel("chart-3")
    assert ch.legend_place() == [0.05, 0.95]
    legend = ch.legend_item()
    w.dashboard._area_for("chart-3")._docks[ch].raise_()
    T._pump(qapp, timeout=0.1)
    r = legend.mapRectToParent(legend.boundingRect())
    box = legend.parentItem().boundingRect()
    assert abs(r.left() - box.left() - 0.05 * box.width()) <= 1.5       # its left edge
    assert abs(r.bottom() - box.top() - 0.95 * box.height()) <= 1.5     # its bottom edge


@pytest.mark.ui
def test_a_y_zoom_is_kept_per_layout_and_never_shared(qapp, make_window, tmp_path):
    """A chart's Y zoom belongs to this bench and to the layout it was made in: the
    same chart id in another layout fits its Y axis itself, and coming back to the
    first layout brings the zoom back. No layout file holds it, and changing it
    writes nothing shared."""
    T = _bench_helpers()
    other = _file(T)
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T), "Other": other})
    main, oth = p.layout_path("Main"), p.layout_path("Other")
    if w._active_layout_stem() != "Main":
        w._open_layout(main)
    raws = (open(main, "rb").read(), open(oth, "rb").read())
    sent = len(hub.published[w])
    ch = w.dashboard.panel("chart-3")
    vb = ch.plot.getViewBox()
    vb.setYRange(0.25, 0.75, padding=0)
    vb.sigRangeChangedManually.emit([False, True])          # the user's Y zoom
    assert w._autosave_timer.isActive()                     # kept with the session
    w._open_layout(oth)
    assert w.dashboard.panel("chart-3").plot.getViewBox().autoRangeEnabled()[1]
    w._open_layout(main)
    vb2 = w.dashboard.panel("chart-3").plot.getViewBox()
    lo, hi = vb2.viewRange()[1]
    assert not vb2.autoRangeEnabled()[1] and (round(lo, 3), round(hi, 3)) == (0.25, 0.75)
    assert (open(main, "rb").read(), open(oth, "rb").read()) == raws
    assert len(hub.published[w]) == sent
    view = w._arrangement_store().view("Main")
    assert view["chart-3"][0] == "chart" and "y" in view["chart-3"][1]


@pytest.mark.ui
def test_a_waterfalls_colour_range_comes_back_after_a_restart(qapp, make_window, tmp_path):
    """The colour range the user dragged a waterfall's colour bar to is kept on this
    bench (per layout) and comes back at the next start."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w = T._bench(qapp, make_window, app_dir)
    pid = w.dashboard.add_panel("waterfall", title="RGA")
    wf = w.dashboard.panel(pid)
    if wf._bar is None:
        pytest.skip("no colour bar in this pyqtgraph")
    wf._bar.setLevels((-9.5, -6.0))                        # as a drag of the bar does
    wf._bar.sigLevelsChanged.emit(wf._bar)                 # (the user's: pyqtgraph's
    assert wf.view_state() == {"levels": [-9.5, -6.0]}     # region drag emits it)
    T._autosave(w)
    w.close()
    w2 = T._bench(qapp, make_window, app_dir)
    wf2 = w2.dashboard.panel(pid)
    assert wf2.view_state() == {"levels": [-9.5, -6.0]}
    assert tuple(round(v, 3) for v in wf2._bar.levels()) == (-9.5, -6.0)
    wf2.clear_history()                                    # a new slice fits it again
    assert wf2.view_state() is None


@pytest.mark.ui
def test_a_legend_let_go_outside_its_plot_comes_back_to_its_edge(qapp, make_window, tmp_path):
    """A legend dragged past the edge of its plot is put back inside, at that edge,
    when the mouse is let go: what is kept is what is on screen, and it is never
    lost from sight."""
    T = _bench_helpers()
    w = T._bench(qapp, make_window, tmp_path / "A")
    pid = w.dashboard.panels()[0].panel_id
    ch = w.dashboard.panel(pid)
    legend = ch.legend_item()
    _drag_legend(qapp, w, ch, -900, 0)                    # far past the left edge
    box = legend.parentItem().boundingRect()
    r = legend.mapRectToParent(legend.boundingRect())
    assert abs(r.left() - box.left()) <= 1.0
    assert ch.legend_place()[0] == 0.0
    assert A.legends_of(w._arranger.tree()) == {pid: ch.legend_place()}


# -- review fixes (PR 15): a newer order here, legends through a rollback, the landing --

def _reroute(qapp, T, w, key, pid="bars-1"):
    """Unroute ``key`` and route it again, as two clicks in the Route menu do within
    the autosave debounce: the channel goes to the end, the routes are the same (no
    content change, so the layout file keeps its entry, Q-A8)."""
    w.dashboard.set_route(key, pid, False)
    T._pump(qapp, timeout=0.05)
    w.dashboard.set_route(key, pid, True)
    T._pump(qapp, timeout=0.05)


@pytest.mark.ui
@pytest.mark.parametrize("kind", ["solo", "hub"])
def test_an_order_not_yet_written_wins_over_the_files_older_entry(
        qapp, make_window, tmp_path, kind):
    """A re-route waits for the next content write (Q-A8), so the layout file still
    holds the old entry. Opening the layout again from its file (another layout and
    back; File ▸ Open of it) shows this bench's newer order, and its memory keeps it;
    a colleague's order that reached the file since wins at the next open."""
    T = _bench_helpers()
    if kind == "solo":
        w = T._bench(qapp, make_window, tmp_path / "A")
        p = w._project_mgr.active
        os.makedirs(p.layouts_dir, exist_ok=True)
        T._write(p.layout_path("Main"), _file(T))
        T._write(p.layout_path("Other"), T._file())
        w._open_layout(p.layout_path("Main"))
        hub = None
    else:
        w, hub, p = T._hub_bench(qapp, make_window, tmp_path,
                                 {"Main": _file(T), "Other": T._file()})
        if w._active_layout_stem() != "Main":
            w._open_layout(p.layout_path("Main"))
    main, other = p.layout_path("Main"), p.layout_path("Other")
    assert _shown_order(w)["bars-1"] == ORDER["bars-1"] == [S[2], S[0], S[1]]
    _reroute(qapp, T, w, S[2])
    mine = [S[0], S[1], S[2]]
    assert _shown_order(w)["bars-1"] == mine
    w._open_layout(other)                          # (runs the pending autosave first)
    assert T._read(main)["panel_order"]["bars-1"] == ORDER["bars-1"]   # not written
    w._open_layout(main)
    assert _shown_order(w)["bars-1"] == mine
    w._open_layout(main)                           # File ▸ Open of the open layout
    assert _shown_order(w)["bars-1"] == mine
    T._autosave(w)
    assert w._arrangement_store().order("Main")["bars-1"] == ("bars", mine)
    T._rename(w, "Edited here", pid="chart-3")     # the next content write takes it
    T._autosave(w)
    assert T._read(main)["panel_order"]["bars-1"] == mine
    theirs = [S[1], S[2], S[0]]                    # a colleague's newer order
    data = T._read(main)
    data["panel_order"]["bars-1"] = theirs
    if hub is not None:
        hub.put({"Main": data, "Other": T._read(other)})
        _reopen(qapp, T, w)
    else:
        T._write(main, data)
        w._open_layout(other)
        w._open_layout(main)
    assert _shown_order(w)["bars-1"] == theirs


@pytest.mark.ui
def test_a_colleagues_order_wins_over_this_benchs_session_at_a_restart(
        qapp, make_window, tmp_path):
    """This bench's working.json holds the order it last showed; a colleague changed
    the order in the shared file while this bench was closed. The restart shows the
    colleague's order (1.4.3 took working.json's, and its next content write put the
    old order back over the colleague's); an entry this bench changed itself since
    it last saw the file still wins."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": _file(T)})
    _reroute(qapp, T, w, S[0], pid="numeric-2")    # this bench's own, not written yet
    T._autosave(w)
    w.close()
    data = T._read(p.layout_path("Main"))
    theirs = [S[1], S[2], S[0]]
    data["panel_order"]["bars-1"] = theirs         # arrived while closed
    T._write(p.layout_path("Main"), data)
    w2 = T._bench(qapp, make_window, app_dir)
    assert w2._active_layout_stem() == "Main"
    assert _shown_order(w2)["bars-1"] == theirs
    assert _shown_order(w2)["numeric-2"] == [S[1], S[2], S[0]]   # (S1 to the end)
    assert _shown_order(w2)["chart-3"] == ORDER["chart-3"]


def _legend_key(T, place):
    """The shared arrangement K0 with the legend of chart-1 dragged to ``place``."""
    tree = copy.deepcopy(T.K0)
    tree["legends"] = {"chart-1": list(place)}
    return T._key(tree)


def _blob_at(qapp, T, w, size):
    """This bench's blob of the arrangement on screen, as written at another window
    size (other bytes, the same arrangement: what a 1.4.2 write leaves)."""
    old = (w.width(), w.height())
    w.resize(*size)
    T._pump(qapp, timeout=0.2)
    blob = w._b64(w.workspace.saveState())
    w.resize(*old)
    T._pump(qapp, timeout=0.2)
    return blob


@pytest.mark.ui
def test_a_rollback_and_re_upgrade_keeps_a_shared_legend_and_makes_nothing_local(
        qapp, make_window, tmp_path):
    """A colleague shared the arrangement with a legend dragged aside. This bench is
    rolled back to 1.4.2, which rewrites working.json with its own blob (the same
    splits; it cannot see the legend), then upgraded again. Nothing was rearranged:
    the legend stays where the Share has it, and no arrangement of this bench's own
    (``local``) or kept-back one (``before``) appears."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path,
                             {"Main": T._file(key=_legend_key(T, (0.1, 0.9)))})
    assert w.dashboard.panel("chart-1").legend_place() == [0.1, 0.9]
    T._autosave(w)
    store_path = w._arrangement_store().path
    data = T._read(p.working_path)
    data["dock"]["workspace"] = _blob_at(qapp, T, w, (800, 740))   # 1.4.2's write
    data.pop("panel_order", None)
    w.close()
    T._write(p.working_path, data)
    w2 = T._bench(qapp, make_window, app_dir)
    assert w2._active_layout_stem() == "Main"
    assert w2.dashboard.panel("chart-1").legend_place() == [0.1, 0.9]
    store = A.ArrangementStore.load(store_path)
    assert store.local("Main") is None
    assert (store.record("Main") or {}).get("before") is None


@pytest.mark.ui
def test_a_solo_rollback_and_re_upgrade_keeps_a_dragged_legend(qapp, make_window, tmp_path):
    """Solo project: the user dragged a legend (saved into the layout's key). Rolled
    back to 1.4.2, which rewrites working.json and the layout file whole (no key, its
    own blob of the same arrangement), and upgraded again: the legend stays, nothing
    is kept back as an older version's arrangement, and the next write of the layout
    carries the legend in its key."""
    from tests.test_layout_fidelity import _drag_legend
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w = T._bench(qapp, make_window, app_dir)
    p = w._project_mgr.active
    path = p.layout_path("Main")
    os.makedirs(p.layouts_dir, exist_ok=True)
    T._write(path, T._file())
    w._open_layout(path)
    T._pump(qapp, timeout=0.2)
    _drag_legend(qapp, w, w.dashboard.panel("chart-1"), -150, 120)
    place = w.dashboard.panel("chart-1").legend_place()
    assert place is not None
    w._save_arrangement()
    T._autosave(w)
    assert T._read(path)["arrangement"]["legends"] == {"chart-1": place}
    blob = _blob_at(qapp, T, w, (800, 740))
    w.close()
    for f in (p.working_path, path):               # 1.4.2's whole rewrites
        d = T._read(f)
        d["dock"]["workspace"] = blob
        d.pop("panel_order", None)
        d.pop("arrangement", None)
        T._write(f, d)
    w2 = T._bench(qapp, make_window, app_dir)
    assert w2._active_layout_stem() == "Main"
    assert w2.dashboard.panel("chart-1").legend_place() == place
    assert (w2._arrangement_store().record("Main") or {}).get("before") is None
    T._rename(w2, "edit")
    T._autosave(w2)
    assert T._read(path)["arrangement"]["legends"] == {"chart-1": place}


@pytest.mark.ui
def test_the_first_upgrade_does_not_count_a_shared_legend_as_a_rearrangement(
        qapp, make_window, tmp_path):
    """A bench that never ran 1.4.3, with its 1.4.2 session of the layout (the same
    splits as the colleague's Share), opens a Share whose legend is dragged aside.
    1.4.2 could not keep a legend's place, so the legend is no arrangement of this
    bench's own: no "Yours is kept" notice, nothing kept back, the Share shown."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w, hub, p = T._hub_bench(qapp, make_window, tmp_path, {"Main": T._file(key=T._key(T.K0))})
    T._autosave(w)
    blob = w._b64(w.workspace.saveState())
    store_path = w._arrangement_store().path
    w.close()
    os.remove(store_path)                          # a bench that never ran 1.4.3
    sess = {k: v for k, v in T._read(p.working_path).items()
            if k in ("version", "devices", "layout", "dock", "active_layout")}
    sess["dock"]["workspace"] = blob
    sess["active_layout"] = "Main"
    T._write(p.working_path, sess)
    T._write(p.layout_path("Main"), T._file(key=_legend_key(T, (0.1, 0.9))))
    w2 = T._bench(qapp, make_window, app_dir)
    assert w2._active_layout_stem() == "Main"
    assert "Yours is kept" not in w2.statusBar().currentMessage()
    assert (w2._arrangement_store().record("Main") or {}).get("before") is None
    assert w2.dashboard.panel("chart-1").legend_place() == [0.1, 0.9]


T0_CAMPAIGN, T1_CAMPAIGN = 1_700_000_000.0, 1_700_003_600.0


def _zoom_chart(w, lo=10.0, hi=20.0):
    ch = [q for q in w.dashboard.panels() if q.kind == "chart"][0]
    ch.apply_config({"logy": False})
    vb = ch.plot.getViewBox()
    vb.setYRange(lo, hi, padding=0)
    vb.sigRangeChangedManually.emit([False, True])     # the user's Y zoom
    return ch


def _y_of(w):
    ch = [q for q in w.dashboard.panels() if q.kind == "chart"][0]
    vb = ch.plot.getViewBox()
    return [round(v, 3) for v in vb.viewRange()[1]], bool(vb.autoRangeEnabled()[1])


@pytest.mark.ui
@pytest.mark.parametrize("zoomed", ["live", "finished"])
def test_a_kept_y_zoom_survives_the_landing_on_a_finished_campaign(
        qapp, make_window, tmp_path, zoomed):
    """Opening a project whose campaign is finished parks the clock on it, and
    leaving it goes back to live: both are a new time window, which fits Y again.
    Neither is the user's navigation, so the Y zoom this bench keeps for the layout
    comes back over it, the next write keeps it, and so does a restart."""
    T = _bench_helpers()
    app_dir = tmp_path / "A"
    w = T._bench(qapp, make_window, app_dir)
    if w.replay is None:
        pytest.skip("no durable store: no time navigation")
    live = w._project_mgr.track(str(tmp_path / "Live"), "Live")
    done = w._project_mgr.track(str(tmp_path / "Done"), "Done")
    assert done.set_span(T0_CAMPAIGN, T1_CAMPAIGN)
    first, second = (live, done) if zoomed == "live" else (done, live)
    w._switch_project(first.id)
    T._pump(qapp, timeout=0.1)
    _zoom_chart(w)
    T._autosave(w)
    stem = w._active_layout_stem()
    store = w._arrangement_store()
    key = stem if stem is not None else A.UNBOUND
    assert store.view(key)
    w._switch_project(second.id)
    T._pump(qapp, timeout=0.1)
    w.statusBar().clearMessage()
    w._switch_project(first.id)
    T._pump(qapp, timeout=0.1)
    assert _y_of(w) == ([10.0, 20.0], False)
    assert "shows the Y range you set last time" in w.statusBar().currentMessage()
    T._autosave(w)
    assert w._arrangement_store().view(key)
    w.close()
    w2 = T._bench(qapp, make_window, app_dir)
    assert w2._project_mgr.active.id == first.id
    assert _y_of(w2) == ([10.0, 20.0], False)
