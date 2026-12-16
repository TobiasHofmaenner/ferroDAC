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
    data = {"panel_order": {"bars-1": ["x", "y"], "chart-2": ["p", "q"],
                            "numeric-3": ["m", "n"], "gone-9": ["a", "b"]}}
    out = PO.merged(data, layout, {"bars-1": ["y", "x"]}, owned={"bars-1", "numeric-3"})
    # ours replaces, one it decided has none (fewer than two channels), a colleague's
    # it never knew stays, a panel no longer in the layout takes its entry with it
    assert out == {"bars-1": ["y", "x"], "chart-2": ["p", "q"]}
    assert PO.merged(None, layout, {}, set()) == {}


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


def _as_142_writes(data, w, title=None):
    """What a 1.4.2 bench's autosave writes for this layout: its whole session
    (_session_data) — the layout (a content edit when ``title`` is given), its
    devices, window and blob — and nothing it does not know: no ``panel_order``,
    no ``arrangement``."""
    layout = copy.deepcopy(data["layout"])
    if title is not None:
        layout["panels"][2]["title"] = title
    return {"version": 1, "devices": [{"uuid": "dev-142", "driver": "fake_psu"}],
            "layout": layout,
            "dock": {"geometry": "GEO-142", "window": "WIN-142",
                     "workspace": w._b64(w.workspace.saveState())}}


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
    for i in range(10):
        hub.put({"Main": _as_142_writes(T._read(path), w)})   # a 1.4.2 autosave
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
