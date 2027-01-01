"""Procedures in the app (DESIGN §18.4 "Instances belong to the project", "Runs",
"The doc write", "Plots", "The UI"): the ProcedureHost, the dashboard's procedure
ports, the chart menu, the Procedures dock, the doc write service, the render FIFO,
the control verbs and the local-only result tags — against real offscreen windows."""

from __future__ import annotations

import json
import os
import time
import uuid

import numpy as np
import pytest

pytestmark = pytest.mark.ui

KEY = "gauge/p1"


def _pump(qapp, cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _gauge(w, unit="mbar"):
    """A routable float source ``gauge/p1`` (as a device source port)."""
    from ferrodac.ui.workspace import SourcePort
    w.dashboard._sources[KEY] = SourcePort(KEY, "Chamber gauge", "float", unit,
                                           "Gauge", "device")
    w.procedures._refresh_units()


def _store_curve(w, t0, n=900, tau=60.0, floor=1e-4):
    """Pump-down samples of ``gauge/p1`` (mbar, 1 Hz) in the window's store."""
    st = w.store_writer.store
    st.add_source(KEY, unit="mbar")
    ts = t0 + np.arange(n) * 1.0
    st.append(KEY, ts, 1013.0 * np.exp(-(ts - t0) / tau) + floor, epoch="e0")
    st.finalize_rollups(KEY)
    return ts


def _add_pumpdown(w, *, enable=False, route=True):
    host = w.procedures
    pid = host.add("pumpdown", trust=True)
    if route:
        _gauge(w)
        w.dashboard.set_route(KEY, w.dashboard.procedure_sink_key(pid, "pressure"), True)
    if enable:
        assert host.set_enabled(pid, True, trust=True)
    return host, pid


def _state(qapp, host, pid, pred, timeout=10.0):
    _pump(qapp, lambda: host.state(pid) is not None and pred(host.state(pid)), timeout)
    return host.state(pid)


# -- ports, bindings, layouts ------------------------------------------------------
def test_ports_follow_instances_and_bindings_live_in_the_project(qapp, make_window):
    w = make_window()
    host, pid = _add_pumpdown(w)
    dash = w.dashboard
    sk = dash.procedure_sink_key(pid, "pressure")
    port = dash._sinks[sk]
    assert port.kind == "procedure" and port.single_bind and port.unit == "mbar"
    assert port.name == "Pump-down time · Chamber pressure"
    # the binding is persisted in instances.json, not in the layout
    with open(host.instances_path(), encoding="utf-8") as fh:
        saved = json.load(fh)["instances"]
    assert saved[0]["bindings"] == {"pressure": KEY}
    assert saved[0]["template"] == "pumpdown"
    assert saved[0]["file"] == "procedures/pumpdown.py"
    assert all(sk not in v for v in dash.export_layout()["routes"].values())
    # clear_layout and a named-layout open keep the ports AND the binding
    dash.clear_layout()
    assert sk in dash._sinks and dash.procedure_bindings() == {sk: KEY}
    dash.import_layout({"panels": [{"id": "chart-9", "kind": "chart"}], "routes": {}})
    assert sk in dash._sinks and dash.procedure_bindings() == {sk: KEY}
    # unrouting from the Sources panel updates the instance
    dash.set_route(KEY, sk, False)
    assert host.entry(pid)["bindings"] == {}
    # a layout that still routes a procedure sink: the host adopts it
    dash.import_layout({"routes": {KEY: [sk]}})
    assert host.entry(pid)["bindings"] == {"pressure": KEY}
    host.remove(pid)
    assert sk not in dash._sinks and dash.procedure_bindings() == {}


def test_ports_follow_the_project_switch(qapp, make_window, tmp_path):
    w = make_window()
    host, pid = _add_pumpdown(w)
    sk = w.dashboard.procedure_sink_key(pid, "pressure")
    first = w._project_mgr.active.id
    other = w._project_mgr.track(str(tmp_path / "other"), name="Other")
    w._switch_project(other.id)
    assert host.entries() == [] and sk not in w.dashboard._sinks
    w._switch_project(first)
    assert [e["id"] for e in host.entries()] == [pid]
    assert w.dashboard.procedure_bindings() == {sk: KEY}


def test_compatible_sinks_skip_derived_sources(qapp, make_window):
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    host, pid = _add_pumpdown(w, route=False)
    _gauge(w)
    sk = w.dashboard.procedure_sink_key(pid, "pressure")
    derived = SourcePort("cur/x", "Derived", "float", "mbar", "Cursor 1", "virtual")
    derived.proc_id = "cur1"
    w.dashboard._sources["cur/x"] = derived
    assert sk in [k for k, _ in w.dashboard.compatible_sinks(KEY)]
    assert sk not in [k for k, _ in w.dashboard.compatible_sinks("cur/x")]
    # a derived binding that still arrives (layout.route) is flagged on the badge
    w.dashboard.set_route("cur/x", sk, True)
    text, amber, tip = host.badge(pid)
    assert text == "1/1 routed" and amber and "derived" in tip


def test_sinks_panel_leaves_procedure_sinks_to_the_dock(qapp, make_window):
    w = make_window()
    host, pid = _add_pumpdown(w)
    w.sinks_panel._last_sig = None
    w.sinks_panel._rebuild()
    assert not any(k.startswith("proc/") for k in w.sinks_panel._cards)


# -- the dock, the navigator, the tag dialog ----------------------------------------
def test_dock_card_follows_the_host_and_enabled_persists_per_machine(
        qapp, make_window, tmp_path):
    app_dir = tmp_path / "data"
    w = make_window(app_dir=app_dir)
    host, pid = _add_pumpdown(w, route=False)
    panel = w.procedures_panel
    card = panel.card(pid)
    assert card is not None and card.badge.text() == "0/1 routed"
    assert not card.switch.isChecked()
    _gauge(w)
    w.dashboard.set_route(KEY, w.dashboard.procedure_sink_key(pid, "pressure"), True)
    _pump(qapp, lambda: panel.card(pid).badge.text() == "1/1 routed")
    assert panel.card(pid).badge.text() == "1/1 routed"
    panel.card(pid).switch.setChecked(True)          # trusted at add (trust=True)
    _state(qapp, host, pid, lambda s: s.enabled)
    assert _pump(qapp, lambda: panel.card(pid).switch.isChecked())
    assert _pump(qapp, lambda: [r["id"] for r in w.navigator.section_items(
        "Procedures")] == [pid])
    local = os.path.join(host.project.path, "procedures", "local.json")
    with open(local, encoding="utf-8") as fh:
        assert json.load(fh)["enabled"][pid] is True
    w.close()
    w2 = make_window(app_dir=app_dir)
    st = _state(qapp, w2.procedures, pid, lambda s: s.enabled)
    assert st.enabled                                 # this machine switched it on


def test_tag_dialog_offers_enabled_trigger_kinds(qapp, make_window):
    from ferrodac.ui.docks import _MarkerDialog
    w = make_window()
    host, pid = _add_pumpdown(w, enable=True)
    _state(qapp, host, pid, lambda s: s.enabled)
    kinds = w._procedure_trigger_kinds()
    assert kinds == [("pumpdown", "Pump-down time")]
    dlg = _MarkerDialog(proc_kinds=kinds)
    idx = dlg._kind.findData("pumpdown")
    assert idx >= 0 and "Pump-down time" in dlg._kind.itemText(idx)
    dlg._kind.setCurrentIndex(idx)
    assert dlg.kind() == "pumpdown"


# -- the chart menu -----------------------------------------------------------------
def test_chart_menu_lists_manual_triggers_and_places_the_tag(qapp, make_window):
    w = make_window()
    host, pid = _add_pumpdown(w)
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    t = time.time() - 5 * 3600                       # its 3 h timeout has passed
    entries = chart.procedure_menu_entries(t)
    assert [e[0] for e in entries] == ["Enable and run: Pump-down time"]
    assert host.set_enabled(pid, True, trust=True)
    _state(qapp, host, pid, lambda s: s.enabled)
    label, enabled, _tip, cb = chart.procedure_menu_entries(t)[0]
    assert label == "Pump-down time" and enabled
    cb(t)
    def placed():
        return [m for m in w.dashboard.markers.all() if m.kind == "pumpdown"]
    _pump(qapp, placed, 10.0)
    tags = placed()
    assert len(tags) == 1 and tags[0].t == pytest.approx(t)
    assert f"procedure:{pid}" in tags[0].refs
    # an unrouted instance is greyed with the reason
    w.dashboard.set_route(KEY, w.dashboard.procedure_sink_key(pid, "pressure"), False)
    _state(qapp, host, pid, lambda s: s.routed == 0)
    label, enabled, _tip, cb = chart.procedure_menu_entries(t)[0]
    assert "unrouted" in label and not enabled and cb is None
    # off-screen copies never get the submenu
    cp = w.dashboard.offscreen_copy(chart, {})
    try:
        assert cp._proc_menu_provider is None
    finally:
        cp.deleteLater()
    _pump(qapp, lambda: host.runner.wait_idle(0.01), 15.0)


def test_chart_menu_offers_a_just_added_procedure_as_off(qapp, make_window, monkeypatch):
    """Until the runner's thread has reported an instance's state (a moment after it
    was added; longer on a busy PC) the menu listed it like an enabled one, so a
    click placed its trigger and nothing ran. Unknown counts as off, as on the card."""
    w = make_window()
    host, _pid = _add_pumpdown(w)
    monkeypatch.setattr(host, "state", lambda pid: None)
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    entries = chart.procedure_menu_entries(time.time())
    assert [e[0] for e in entries] == ["Enable and run: Pump-down time"]


# -- a run end to end -----------------------------------------------------------------
def test_run_at_end_to_end_writes_block_plot_and_result(qapp, make_window):
    from ferrodac.procedures.context import NAMESPACE
    w = make_window()
    now = time.time()
    t_start = now - 3000.0
    _store_curve(w, t_start)
    host, pid = _add_pumpdown(w, enable=True)
    _state(qapp, host, pid, lambda s: s.enabled)
    host.run_at(pid, t_start)
    st = _state(qapp, host, pid, lambda s: (s.last_result or {}).get("status")
                in ("done", "failed"), timeout=60.0)
    assert st.last_result["status"] == "done", st.error
    assert st.last_result["result"] == "ok", st.last_result
    trig = [m for m in w.dashboard.markers.all() if m.kind == "pumpdown"]
    assert len(trig) == 1
    event_id = trig[0].id
    readme = os.path.join(host.project.path, "README.md")
    with open(readme, encoding="utf-8") as fh:
        text = fh.read()
    assert f'ferrodac:block id="{pid}:{event_id}"' in text
    assert "## Pumpdown" in text
    # the start pressure is read AT the trigger time, which sits on the first stored
    # sample (a coverage edge the resolver reads as a gap when a window ends there)
    assert "n/a" not in text and "1.01e3 mbar" in text, text
    png = os.path.join(host.project.path, "reports", "procedures", pid, event_id,
                       "plot.png")
    assert os.path.isfile(png)
    rid = uuid.uuid5(NAMESPACE, f"{pid}:{event_id}:0").hex
    res = w.dashboard.markers.get(rid)
    assert res is not None and res.kind == "result" and res.origin_kind == "procedure"
    assert f"procedure:{pid}" in res.refs and res.origin_id == pid
    assert float(res.payload["dt_s"]) == pytest.approx(60.0 * np.log(1013.0 / 9e-4),
                                                       abs=2.0)
    # Run again replaces the same block and updates the same result tag
    v0 = res.version
    host.run_again(pid)
    _pump(qapp, lambda: (w.dashboard.markers.get(rid) or res).version > v0, 60.0)
    assert w.dashboard.markers.get(rid).version > v0
    _pump(qapp, lambda: host.runner.wait_idle(0.01), 30.0)
    with open(readme, encoding="utf-8") as fh:
        assert fh.read().count(f'ferrodac:block id="{pid}:{event_id}"') == 1


def test_paused_without_a_durable_store(qapp, make_window, monkeypatch):
    from ferrodac.procedures import ProcedureError
    w = make_window()
    host, pid = _add_pumpdown(w)
    monkeypatch.setattr(w, "resolver", None)
    assert host.paused
    with pytest.raises(ProcedureError, match="durable store disabled"):
        host.run_at(pid, time.time())
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    label, enabled, _tip, _cb = chart.procedure_menu_entries(time.time())[0]
    assert "paused" in label and not enabled


# -- local-only tags ---------------------------------------------------------------
def test_local_only_result_tag_is_not_published(qapp, make_window):
    w = make_window()
    sent = []

    class FakeSync:
        def publish(self, m):
            sent.append(m.id)
    w.hub._tagsync = FakeSync()
    w.hub._wire_tags()
    try:
        host = w.procedures
        shared = host._upsert_tag({"id": "a" * 32, "kind": "result", "label": "r",
                                   "t": time.time(), "origin_kind": "procedure",
                                   "refs": ["procedure:x"]})
        local = host._upsert_tag({"id": "b" * 32, "kind": "procedure-error",
                                  "label": "e", "t": time.time(), "severity": "error",
                                  "origin_kind": "procedure", "local": True})
        assert shared in sent and local not in sent
        assert w.dashboard.markers.is_local_only(local)
        m = w.dashboard.markers.get(shared)
        assert m.refs == ["procedure:x"] and m.immutable
    finally:
        w.hub._unwire_tags()
        w.hub._tagsync = None


# -- the render FIFO ---------------------------------------------------------------
def test_render_fifo_serialises_two_jobs(qapp, make_window, tmp_path):
    from ferrodac.ui.panels import PANEL_TYPES
    w = make_window()
    now = time.time()
    order = []
    panels = []
    for name in ("one", "two"):
        p = PANEL_TYPES["chart"][1]()
        p.panel_id = name
        panels.append(p)
    w._render_offscreen([panels[0]], now - 60, now, str(tmp_path), None,
                        lambda files: order.append(("one", files)), prebuilt=True,
                        sources=lambda: [])
    w._render_offscreen([panels[1]], now - 60, now, str(tmp_path), None,
                        lambda files: order.append(("two", files)), prebuilt=True,
                        sources=lambda: [])
    assert w._plot_render is not None and len(w._render_queue) == 1
    assert _pump(qapp, lambda: len(order) == 2, 20.0)
    assert [o[0] for o in order] == ["one", "two"]
    assert os.path.basename(order[0][1][0]["abspath"]) == "one.png"
    assert os.path.basename(order[1][1][0]["abspath"]) == "two.png"


def test_render_fifo_survives_a_job_that_cannot_start(qapp, make_window, tmp_path,
                                                      monkeypatch):
    """A job whose start raises (its folder cannot be made; anything else) ends with
    done([]) and the queue moves on — it never strands the jobs behind it."""
    from ferrodac.ui.panels import PANEL_TYPES
    w = make_window()
    now = time.time()
    order = []
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")

    def chart(name):
        p = PANEL_TYPES["chart"][1]()
        p.panel_id = name
        return p
    w._render_offscreen([chart("one")], now - 60, now, str(tmp_path), None,
                        lambda f: order.append(("one", f)), prebuilt=True,
                        sources=lambda: [])
    w._render_offscreen([chart("bad")], now - 60, now, str(blocker / "sub"), None,
                        lambda f: order.append(("bad", f)), prebuilt=True,
                        sources=lambda: [])
    w._render_offscreen([chart("three")], now - 60, now, str(tmp_path), None,
                        lambda f: order.append(("three", f)), prebuilt=True,
                        sources=lambda: [])
    assert _pump(qapp, lambda: len(order) == 3, 20.0), order
    assert [o[0] for o in order] == ["one", "bad", "three"]
    assert order[1][1] == [] and order[2][1]
    # an exception escaping the start itself: done([]) once, the next job runs
    real = w._start_offscreen

    def boom(job):
        if job["label"] == "boom":
            raise RuntimeError("injected")
        real(job)
    monkeypatch.setattr(w, "_start_offscreen", boom)
    order.clear()
    w._render_offscreen([chart("b")], now - 60, now, str(tmp_path), None,
                        lambda f: order.append(("boom", f)), prebuilt=True,
                        sources=lambda: [], label="boom")
    w._render_offscreen([chart("four")], now - 60, now, str(tmp_path), None,
                        lambda f: order.append(("four", f)), prebuilt=True,
                        sources=lambda: [])
    assert _pump(qapp, lambda: len(order) == 2, 20.0), order
    assert order[0] == ("boom", []) and order[1][1]


def test_a_queued_recording_export_renders_the_charts_there_when_it_starts(
        qapp, make_window, tmp_path):
    """The recording export waits behind a procedure plot; a layout opened meanwhile
    deletes the panels that were there when it was asked for."""
    from ferrodac.ui.panels import PANEL_TYPES
    w = make_window()
    now = time.time()
    rec = w.dashboard.markers.add(now - 120, "run", kind="recording", t_end=now - 60)
    p = PANEL_TYPES["chart"][1]()
    p.panel_id = "procplot"
    first, got = [], []
    w._render_offscreen([p], now - 60, now, str(tmp_path / "a"), None, first.append,
                        prebuilt=True, sources=lambda: [])
    w._render_recording_plots(rec, str(tmp_path / "rec"), on_done=got.append)
    w.dashboard.import_layout({"panels": [{"id": "chart-9", "kind": "chart"}],
                               "routes": {}})
    assert _pump(qapp, lambda: got, 30.0)
    assert [os.path.basename(f["abspath"]) for f in got[0]] == ["chart-9.png"]


# -- the doc write service ---------------------------------------------------------
def test_doc_write_service_file_path(qapp, tmp_path):
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    from ferrodac.procedures import docsection
    from ferrodac.ui.docs import DocWriteService
    p = tmp_path / "README.md"
    p.write_text("# Report\n\n## Pumpdown\n\ntext\n", encoding="utf-8")
    svc = DocWriteService()
    got = []
    svc.write(str(p), lambda t: docsection.upsert_block(t, "Pumpdown", "i:e", "BODY"),
              got.append)
    assert _pump(qapp, lambda: got)
    assert got[0].action == docsection.INSERTED
    assert docsection.find_block(p.read_text(encoding="utf-8"), "i:e") is not None


def test_doc_write_applies_inside_an_open_docview(qapp, tmp_path):
    """Solo mode: the block is applied in the editor and saved by it — the file and
    the editor both hold it, and the editor's next save does not lose it."""
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    from ferrodac.procedures import docsection
    from ferrodac.ui.docs import DocView, DocWriteService
    p = tmp_path / "README.md"
    p.write_text("# Report\n\n## Pumpdown\n\nmy notes\n", encoding="utf-8")
    dv = DocView()
    dv.resize(640, 400)
    try:
        dv.open(str(p))
        assert _pump(qapp, lambda: dv.js_ready, 30.0)
        texts = []
        _pump(qapp, lambda: (dv.current_text(texts.append) or True) and bool(
            texts and isinstance(texts[-1], str) and "my notes" in texts[-1]), 20.0)
        svc = DocWriteService()
        assert svc.view_for(str(p)) is dv
        got = []
        svc.write(str(p), lambda t: docsection.upsert_block(t, "Pumpdown", "i:e",
                                                           "BODY LINE"), got.append)
        assert _pump(qapp, lambda: got, 20.0)
        assert got[0].action == docsection.INSERTED
        assert _pump(qapp, lambda: "BODY LINE" in p.read_text(encoding="utf-8"), 10.0)
        cur = []
        _pump(qapp, lambda: (dv.current_text(cur.append) or True) and bool(
            cur and isinstance(cur[-1], str) and "BODY LINE" in cur[-1]), 10.0)
        assert docsection.find_block(cur[-1], "i:e") is not None
        assert "my notes" in cur[-1]
        # an edit in the editor afterwards keeps the block (rides the editor's save)
        dv.view.page().runJavaScript("window.__doc.insert('\\nmore')")
        assert _pump(qapp, lambda: "more" in p.read_text(encoding="utf-8"), 10.0)
        assert docsection.find_block(p.read_text(encoding="utf-8"), "i:e") is not None
    finally:
        dv.deleteLater()


# -- the control surface ----------------------------------------------------------
def test_procedure_verbs_round_trip(qapp, control_surface):
    w, s = control_surface
    temps = s.dispatch("procedure.templates", {})
    assert "pumpdown" in [t["id"] for t in temps]
    added = s.dispatch("procedure.add", {"template": "pumpdown", "name": "Chamber A",
                                         "trust": True})
    pid = added["id"]
    assert added["name"] == "Chamber A"
    assert added["sinks"][0]["key"] == f"proc/{pid}#pressure"
    assert added["sinks"][0]["unit"] == "mbar" and added["sinks"][0]["source"] is None
    _gauge(w)
    s.dispatch("layout.route", {"source_key": KEY, "sink_key": f"proc/{pid}#pressure"})
    listed = s.dispatch("procedure.list", {})
    assert listed[0]["sinks"][0]["source"] == KEY
    assert s.dispatch("procedure.enable", {"id": pid, "on": True})["on"] is True
    _state(qapp, w.procedures, pid, lambda st: st.enabled)
    out = s.dispatch("procedure.run", {"id": pid, "t": time.time() - 5 * 3600})
    assert isinstance(out["run_id"], str) and out["run_id"]
    st = s.dispatch("procedure.status", {"id": pid})
    assert st["id"] == pid and st["enabled"] is True
    assert pid in s.dispatch("procedure.status", {})
    _pump(qapp, lambda: w.procedures.runner.wait_idle(0.01), 30.0)
    assert s.dispatch("procedure.remove", {"id": pid}, confirm=True) == {"ok": True,
                                                                         "id": pid}
    assert s.dispatch("procedure.list", {}) == []
    names = {v["name"]: v for v in s.describe("admin")["verbs"]}
    for verb in ("procedure.add", "procedure.enable", "procedure.run",
                 "procedure.remove"):
        assert names[verb]["scope"] == "admin"


def test_tag_add_takes_kind_severity_refs_payload_and_t_end(qapp, control_surface):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    pid = w._project_mgr.active.id
    t = time.time()
    out = s.dispatch("tag.add", {"label": "start", "kind": "pumpdown",
                                 "severity": "warn", "t": t, "t_end": t + 5,
                                 "payload": {"n": 3},
                                 "refs": ["procedure:abc", "sample:s1"]})
    m = w.dashboard.markers.get(out["id"])
    assert m.kind == "pumpdown" and m.severity == "warn" and m.t_end == t + 5
    assert m.payload == {"n": "3"} and "procedure:abc" in m.refs
    assert "sample:s1" in m.refs and pid in m.projects
    with pytest.raises(ControlError):
        s.dispatch("tag.add", {"label": "x", "refs": ["bogus:1"]})
    with pytest.raises(ControlError):
        s.dispatch("tag.add", {"label": "x", "severity": "loud"})


# -- review follow-ups ---------------------------------------------------------------
def test_a_broken_file_keeps_its_bindings_until_it_loads_again(qapp, make_window):
    """A procedure file that does not parse registers no ports; the coalesced
    ports_changed must not read that as "unrouted" and erase instances.json."""
    w = make_window()
    host, pid = _add_pumpdown(w)
    sk = w.dashboard.procedure_sink_key(pid, "pressure")
    path = host.path(pid)
    with open(path, encoding="utf-8") as fh:
        good = fh.read()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("def broken(:\n")
    host._reload(pid)
    assert host.meta(pid).error and sk not in w.dashboard._sinks
    for _ in range(20):
        qapp.processEvents()
    assert host.entry(pid)["bindings"] == {"pressure": KEY}
    with open(host.instances_path(), encoding="utf-8") as fh:
        assert json.load(fh)["instances"][0]["bindings"] == {"pressure": KEY}
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(good)
    host._reload(pid)
    for _ in range(20):
        qapp.processEvents()
    assert host.entry(pid)["bindings"] == {"pressure": KEY}
    assert w.dashboard.procedure_bindings() == {sk: KEY}
    # a clean file that no longer declares the sink does drop it
    host._metas[pid] = replace_meta(host.meta(pid), sinks={})
    host._on_ports_changed()
    assert host.entry(pid)["bindings"] == {}


def replace_meta(meta, **kw):
    from dataclasses import replace
    return replace(meta, **kw)


def test_a_wrongly_shaped_instances_file_is_set_aside_not_raised(qapp, make_window):
    w = make_window()
    host = w.procedures
    path = host.instances_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"instances": [{"id": "a", "params": "x", "bindings": []},
                                 {"id": "b", "name": ["no"], "bindings": {"s": 3}},
                                 5, {"name": "no id"}]}, fh)
    host.set_project(w._project_mgr.active)          # must not raise
    got = {e["id"]: e for e in host.entries()}
    assert set(got) == {"a", "b"}
    assert got["a"]["params"] == {} and got["a"]["bindings"] == {}
    assert got["b"]["name"] == "b" and got["b"]["bindings"] == {}
    folder = os.path.dirname(path)
    assert any(n.startswith("instances.json.bad-") for n in os.listdir(folder))
    assert "wrong shape" in w.statusBar().currentMessage()
    # not JSON at all: nothing loaded, the original kept aside, no exception
    for n in os.listdir(folder):
        if n.startswith("instances.json.bad-"):
            os.remove(os.path.join(folder, n))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{nope")
    host.set_project(w._project_mgr.active)
    assert host.entries() == []
    assert any(n.startswith("instances.json.bad-") for n in os.listdir(folder))


def _blocking_runner_call(monkeypatch, host, name):
    """Make ``host.runner.<name>`` block until released (a busy instance)."""
    import threading
    gate = threading.Event()
    calls = []

    def blocked(*a, **k):
        calls.append(a)
        gate.wait(30)
        return []
    monkeypatch.setattr(host.runner, name, blocked)
    return gate, calls


def test_build_report_wait_is_cancellable_and_the_button_comes_back(
        qapp, make_window, monkeypatch):
    w = make_window()
    host, pid = _add_pumpdown(w)
    panel = w.procedures_panel
    gate, calls = _blocking_runner_call(monkeypatch, host, "build_report")
    try:
        panel.build_report()
        assert _pump(qapp, lambda: calls, 5.0)
        assert panel.report_btn.text() == "Cancel report"
        task = panel._report_task
        ended = []
        task.done.connect(lambda: ended.append(True))
        t0 = time.monotonic()
        panel.report_btn.click()                 # Cancel: stop waiting at once
        assert panel.report_btn.text() == "Build report"
        assert _pump(qapp, lambda: ended, 5.0), "the pool worker is still waiting"
        assert time.monotonic() - t0 < 3.0
        # a shutdown ends a wait just as quickly (no 900 s join at exit)
        got = []
        task = host.build_report((time.time() - 60, time.time()), got.append)
        ended2 = []
        task.done.connect(lambda: ended2.append(True))
        host._closed = True
        assert _pump(qapp, lambda: ended2, 5.0)
        assert got == []                         # cancelled: no callback
    finally:
        host._closed = False
        gate.set()


def test_run_over_window_lists_its_outcomes(qapp, make_window, monkeypatch):
    from ferrodac.ui import procedures_dock as pd
    w = make_window()
    host, pid = _add_pumpdown(w, enable=True)
    _state(qapp, host, pid, lambda s: s.enabled)
    shown = []

    class Recorder:
        def __init__(self, title, outcomes, parent=None, *, empty=None):
            shown.append((title, outcomes, pd.outcomes_text(outcomes, empty)))

        def show(self):
            pass
    monkeypatch.setattr(pd, "OutcomesDialog", Recorder)
    monkeypatch.setattr(pd.RunWindowDialog, "exec", lambda self: 1)
    now = time.time()
    monkeypatch.setattr(pd.RunWindowDialog, "value",
                        lambda self: (now - 7200, now - 3600))
    w.procedures_panel.run_window(pid)
    assert _pump(qapp, lambda: shown, 30.0)
    title, outcomes, text = shown[0]
    assert title == "Run Pump-down time over a window" and outcomes == []
    assert text.startswith("Nothing ran: Pump-down time found no trigger")


def test_an_unrouted_instance_cannot_run_from_anywhere(qapp, make_window):
    from ferrodac.procedures import ProcedureError
    w = make_window()
    host, pid = _add_pumpdown(w, route=False)
    chart = w.dashboard.panel(w.dashboard.default_sink_id)
    t = time.time() - 5 * 3600
    label, enabled, tip, cb = chart.procedure_menu_entries(t)[0]
    assert "unrouted" in label and not enabled and cb is None and "route" in tip
    for call in (lambda: host.run_at(pid, t), lambda: host.run_window(pid, t, t + 60),
                 lambda: host.run_again(pid, "x")):
        with pytest.raises(ProcedureError, match="route its 1 required sink"):
            call()
    assert not [m for m in w.dashboard.markers.all() if m.kind == "pumpdown"]
    card = w.procedures_panel.card(pid)
    for text in ("▶ Run at…", "Run over window…"):
        assert not card.buttons[text].isEnabled()
        assert "route" in card.buttons[text].toolTip()
    _gauge(w)
    w.dashboard.set_route(KEY, w.dashboard.procedure_sink_key(pid, "pressure"), True)
    assert _pump(qapp, lambda: w.procedures_panel.card(pid).buttons[
        "▶ Run at…"].isEnabled())
    assert chart.procedure_menu_entries(t)[0][0] == "Enable and run: Pump-down time"


def test_trust_from_the_card_rearms_a_changed_file(qapp, make_window):
    from ferrodac.procedures import Status
    w = make_window()
    host, pid = _add_pumpdown(w, enable=True)
    _state(qapp, host, pid, lambda s: s.status == Status.ARMED)
    with open(host.path(pid), "a", encoding="utf-8") as fh:
        fh.write("\n# edited after a git pull\n")
    host._reload(pid)
    st = _state(qapp, host, pid, lambda s: s.status == Status.UNTRUSTED)
    assert st.status == Status.UNTRUSTED
    card = w.procedures_panel.card(pid)
    assert "Trust…" in card.buttons
    assert host.trust(pid, trust=True)
    st = _state(qapp, host, pid, lambda s: s.status == Status.ARMED)
    assert st.status == Status.ARMED and st.enabled
    assert "Trust…" not in w.procedures_panel.card(pid).buttons


def test_update_from_library_asks_first_and_keeps_a_backup(
        qapp, make_window, monkeypatch):
    from qtpy.QtWidgets import QMessageBox
    w = make_window()
    host, pid = _add_pumpdown(w)
    path = host.path(pid)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n# my threshold tweak\n")
    host._refresh_library_state()
    assert host.library_differs(pid)
    answers = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: answers[0])
    w.procedures_panel.update_from_library(pid)
    with open(path, encoding="utf-8") as fh:
        assert "my threshold tweak" in fh.read()           # No: nothing touched
    assert not os.path.exists(path + ".bak")
    answers[0] = QMessageBox.StandardButton.Yes
    w.procedures_panel.update_from_library(pid)
    with open(path, encoding="utf-8") as fh:
        assert "my threshold tweak" not in fh.read()
    with open(path + ".bak", encoding="utf-8") as fh:
        assert "my threshold tweak" in fh.read()           # the edit is kept aside
    assert os.path.exists(os.path.splitext(path)[0] + ".md.bak")
    assert not host.library_differs(pid)


def test_import_refuses_a_duplicate_id_and_asks_before_replacing(
        qapp, make_window, tmp_path):
    from ferrodac.procedures import ProcedureError
    from ferrodac.ui.procedures_host import ImportConflict
    w = make_window()
    host, pid = _add_pumpdown(w)
    proj_py = host.path(pid)
    with open(proj_py, encoding="utf-8") as fh:
        code = fh.read()
    v2 = tmp_path / "pumpdown_v2.py"                 # same ID, another file name
    v2.write_text(code + "\n# v2\n", encoding="utf-8")
    with pytest.raises(ProcedureError, match="already has a procedure with ID"):
        host.import_file(str(v2))
    assert not os.path.exists(os.path.join(os.path.dirname(proj_py), "pumpdown_v2.py"))
    same = tmp_path / "x" / "pumpdown.py"             # same name, other content
    same.parent.mkdir()
    same.write_text(code + "\n# imported\n", encoding="utf-8")
    with pytest.raises(ImportConflict):
        host.import_file(str(same))
    info = host.import_file(str(same), replace=True)
    assert os.path.samefile(info.path, proj_py) and info.source == "project"
    with open(proj_py + ".bak", encoding="utf-8") as fh:
        assert "# imported" not in fh.read()
    fresh = tmp_path / "leak.py"                      # a new ID: the COPY is returned
    fresh.write_text(code.replace('ID = "pumpdown"', 'ID = "leak"'), encoding="utf-8")
    info = host.import_file(str(fresh))
    assert info.id == "leak"
    assert os.path.dirname(info.path) == os.path.dirname(proj_py)


def test_params_keep_their_declared_type(qapp):
    from ferrodac.ui.procedures_dock import SettingsDialog, parse_param
    assert parse_param("3*3600", 10800) == 10800
    assert isinstance(parse_param("3*3600", 10800), int)
    assert parse_param("1e-3", 1e-4) == pytest.approx(1e-3)
    assert parse_param("2", 1.5) == 2.0 and isinstance(parse_param("2", 1.5), float)
    assert parse_param("no", True) is False and parse_param("on", False) is True
    assert parse_param("abc", "x") == "abc" and parse_param("'q'", "x") == "q"
    for bad, default in (("1e-3 mbar", 1e-3), ("3 * x", 10800), ("1.5", 3),
                         ("maybe", True), ("__import__('os')", 1.0)):
        with pytest.raises(ValueError):
            parse_param(bad, default)

    class Meta:
        params = {"threshold": {"value": 1e-3, "label": "Threshold", "unit": "mbar"}}
        heading = doc = ""
    dlg = SettingsDialog({"name": "P", "params": {}}, Meta())
    edit = dlg.params["threshold"][0]
    edit.setText("1e-3 mbar")
    assert not dlg.ok.isEnabled() and "Threshold" in dlg.error.text()
    edit.setText("2e-3")
    assert dlg.ok.isEnabled() and dlg.values()["params"] == {"threshold": 2e-3}
    dlg.deleteLater()


def test_report_not_placed_shows_on_the_card_and_in_the_outcomes(qapp, make_window):
    from dataclasses import replace

    from ferrodac.procedures import RunOutcome, Status
    from ferrodac.ui.procedures_dock import outcomes_text
    oc = RunOutcome("i", "Pumpdown", "r", "k", "e1", time.time(), "done", "warning",
                    block="not_placed",
                    problems=["report not placed in README.md under Pumpdown"])
    text = outcomes_text([oc])
    assert "report not placed" in text and "not_placed" not in text.split("·")[3]
    w = make_window()
    host, pid = _add_pumpdown(w, enable=True)
    st = _state(qapp, host, pid, lambda s: s.enabled)
    host._on_state(pid, replace(st, status=Status.WARNING, last_result={
        "result": "warning", "status": "done", "t": time.time(), "event_id": "e1",
        "problems": ["report not placed in README.md under Pumpdown"]}))
    card = w.procedures_panel.card(pid)
    assert "report not placed" in card.status.text()
    assert "incomplete data" not in card.status.text()


def test_a_renamed_instance_renames_its_sinks_in_the_sources_menu(qapp, make_window):
    w = make_window()
    host, pid = _add_pumpdown(w)
    before = w.sources_panel._signature()
    host.update(pid, name="Chamber A")
    after = w.sources_panel._signature()
    assert after != before
    assert any("Chamber A · Chamber pressure" in str(s) for s in after[2])


def test_plot_replace_is_retried_while_windows_holds_the_png(tmp_path, monkeypatch):
    from ferrodac.ui import docwrite
    src, dst = tmp_path / "a.png", tmp_path / "plot.png"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    real = os.replace
    fails = [2]

    def flaky(a, b):
        if fails[0]:
            fails[0] -= 1
            raise PermissionError(32, "in use")
        real(a, b)
    monkeypatch.setattr(docwrite.os, "replace", flaky)
    monkeypatch.setattr(docwrite, "REPLACE_PAUSE_S", 0.0)
    docwrite.replace_retrying(str(src), str(dst))
    assert dst.read_bytes() == b"new"
    fails[0] = 99
    src.write_bytes(b"newer")
    with pytest.raises(PermissionError):
        docwrite.replace_retrying(str(src), str(dst))
    from ferrodac.ui import procedures_host
    assert procedures_host.replace_retrying is docwrite.replace_retrying


# -- the doc write service: never the file under an open editor ----------------------
class _FakeView:
    """A DocView stand-in: ``replies`` are what ``current_text`` answers, one per
    call (``...`` = never answers); ``apply_text`` records and echoes."""
    collaborating = True
    js_ready = True

    def __init__(self, replies):
        self.replies = list(replies)
        self.applied = []

    def current_text(self, cb):
        r = self.replies.pop(0) if self.replies else ...
        if r is not ...:
            from qtpy.QtCore import QTimer
            QTimer.singleShot(0, lambda: cb(r))

    def apply_text(self, text, cb):
        self.applied.append(text)
        from qtpy.QtCore import QTimer
        QTimer.singleShot(0, lambda: cb(text))


def _svc(monkeypatch, view):
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    from ferrodac.ui.docs import DocWriteService
    svc = DocWriteService()
    svc.REPLY_TIMEOUT_MS, svc.RETRY_MS, svc.VIEW_DEADLINE_MS = 100, 30, 600
    monkeypatch.setattr(DocWriteService, "view_for", staticmethod(lambda path: view))
    return svc


def _upsert(t):
    from ferrodac.procedures import docsection
    return docsection.upsert_block(t, "Pumpdown", "i:e", "BODY")


def test_doc_write_never_writes_the_file_under_a_silent_view(qapp, tmp_path,
                                                             monkeypatch):
    from ferrodac.procedures import NOT_PLACED
    p = tmp_path / "README.md"
    p.write_text("# R\n", encoding="utf-8")
    view = _FakeView([...])                          # a stalled renderer
    svc = _svc(monkeypatch, view)
    got = []
    svc.write(str(p), _upsert, got.append)
    assert _pump(qapp, lambda: got, 5.0)
    assert got[0] is NOT_PLACED and p.read_text(encoding="utf-8") == "# R\n"
    assert view.applied == []


def test_doc_write_waits_for_a_collaborating_view_that_is_not_ready(
        qapp, tmp_path, monkeypatch):
    from ferrodac.procedures import NOT_PLACED, docsection
    p = tmp_path / "README.md"
    p.write_text("# R\n", encoding="utf-8")
    nr = {"notReady": True}
    view = _FakeView([nr, nr, "# R\n\nlive text\n"])  # then the room's state arrives
    svc = _svc(monkeypatch, view)
    got = []
    svc.write(str(p), _upsert, got.append)
    assert _pump(qapp, lambda: got, 5.0)
    assert got[0] is not NOT_PLACED and got[0].action == docsection.HEADING_CREATED
    assert len(view.applied) == 1 and "live text" in view.applied[0]
    assert p.read_text(encoding="utf-8") == "# R\n"  # through the editor, not the file
    # never ready: NOT_PLACED at the deadline, the CRDT and the file untouched
    view2 = _FakeView([nr] * 100)
    svc2 = _svc(monkeypatch, view2)
    got2 = []
    svc2.write(str(p), _upsert, got2.append)
    assert _pump(qapp, lambda: got2, 5.0)
    assert got2[0] is NOT_PLACED and view2.applied == []
    assert p.read_text(encoding="utf-8") == "# R\n"


def test_doc_write_abandoned_by_its_caller_is_not_written(qapp, tmp_path,
                                                          monkeypatch):
    from ferrodac.procedures import NOT_PLACED
    p = tmp_path / "README.md"
    p.write_text("# R\n", encoding="utf-8")
    svc = _svc(monkeypatch, None)                    # no view: the file path
    got, mutated = [], []

    def mutate(t):
        mutated.append(t)
        return _upsert(t)
    svc.write(str(p), mutate, got.append, cancelled=lambda: True)
    assert _pump(qapp, lambda: got, 5.0)
    assert got[0] is NOT_PLACED and mutated == []
    assert p.read_text(encoding="utf-8") == "# R\n"
    got = []
    svc.write(str(p), mutate, got.append, cancelled=lambda: False)
    assert _pump(qapp, lambda: got, 5.0)
    assert "BODY" in p.read_text(encoding="utf-8")   # no view open: the file


# -- the procedure file opens in an editor, never through the OS "open" verb ---------
def test_a_procedure_file_is_never_handed_to_the_os_open_verb(qapp, make_window,
                                                              monkeypatch):
    import subprocess
    w = make_window()
    host, pid = _add_pumpdown(w)
    path = host.path(pid)
    argvs = w._code_editor_argvs
    assert argvs(path, "", env={}, platform="win32") == [["notepad.exe", path]]
    assert argvs(path, "", env={}, platform="darwin") == [["open", "-t", path]]
    assert argvs(path, "", env={"EDITOR": "gedit -s"}, platform="linux",
                 which=lambda n: None) == [["gedit", "-s", path]]
    assert argvs(path, "kate {file}", env={}, platform="linux",
                 which=lambda n: "/usr/bin/xdg-open") == [["kate", path],
                                                         ["xdg-open", path]]
    revealed, started = [], []
    monkeypatch.setattr(w, "_reveal_path", revealed.append)

    def no_editor(argv, **k):
        started.append(argv)
        raise OSError("not found")
    monkeypatch.setattr(subprocess, "Popen", no_editor)
    w._procedure_nav("open_procedure", {"id": pid})
    assert started and all(a[-1] == path for a in started)
    assert revealed == [os.path.dirname(path)]       # the folder, never the .py
    assert "editor command" in w.statusBar().currentMessage()


def test_a_procedure_plot_the_hub_could_not_deliver_fails_with_the_reason(
        qapp, make_window, monkeypatch, tmp_path):
    """ctx.plot over data whose hub read failed (its retries ran out, §22 I-16): no
    plot, and the run's error names the curve and the span — the render job's error
    reaches the procedure (box["job"]["error"]), not just "see the log". A
    procedure's plot is strict past its deadline too (partial_ok=False)."""
    import threading
    import ferrodac.ui.chartfeed as chartfeed
    from ferrodac.procedures.services import PlotJob
    monkeypatch.setattr(chartfeed, "_RETRY_MS", (10, 10, 10))
    w = make_window()
    now = time.time()
    _store_curve(w, now - 3000.0)
    _gauge(w)
    real = w.resolver.query_display

    def hub_gone(series, t0, t1, max_points=2000, local_only=False, bracket=False):
        x, y, _failed = real(series, t0, t1, max_points, local_only, bracket)
        return x[:0], y[:0], [(float(t0), float(t1))]
    monkeypatch.setattr(w.resolver, "query_display", hub_gone)
    dest = str(tmp_path / "run" / "plot.png")
    os.makedirs(os.path.dirname(dest))
    job = PlotJob(keys=(KEY,), names=("Chamber",), units=("mbar",), t0=now - 3000.0,
                  t1=now - 2200.0, title=None, log_y=None, hlines=(), marks=(),
                  dest_path=dest)
    box: dict = {}
    ev = threading.Event()
    w.procedures._start_plot(job, box, ev)
    assert _pump(qapp, ev.is_set, 15.0)
    assert box["job"]["partial_ok"] is False
    err = str(box.get("error"))
    assert err.startswith("the plot could not be rendered: could not read "), err
    assert KEY in err and "no plot was written" in err
    assert "value" not in box and not os.path.exists(dest)


def test_saving_a_procedure_keeps_what_a_sync_brought(qapp, make_window):
    """The instances are read once, when the project is opened. A save is what was
    changed here since, in the file as it is now: a colleague's settings, procedures,
    open questions and a later version's keys stay."""
    w = make_window()
    host, pid = _add_pumpdown(w)
    gone = host.add("pumpdown", trust=True)
    kept = host.add("pumpdown", trust=True)
    path = host.instances_path()

    def read():
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    doc = read()
    mine, _gone, other = doc["instances"]
    assert mine["bindings"] == {"pressure": KEY}
    theirs = {"id": "theirs", "name": "Leak test", "later": [1]}
    asked = [{"at": ["instances", pid, "heading"], "ours": "", "theirs": "Pump"}]
    with open(path, "w", encoding="utf-8") as fh:                   # what a merge left
        json.dump({**doc, "later": 1, "_conflicts": asked, "instances": [
            theirs, {**mine, "heading": "Pump", "params": {"tau": 3}, "bindings": {
                **mine["bindings"], "second": "gauge/p2"}, "later": {"a": 1}}, _gone]}, fh)
    host.update(pid, name="Mine", params={"plot": False})
    host.remove(gone)
    assert read() == {"version": 1, "later": 1, "_conflicts": asked, "instances": [
        theirs, {**mine, "name": "Mine", "heading": "Pump",
                 "params": {"tau": 3, "plot": False},
                 "bindings": {**mine["bindings"], "second": "gauge/p2"}, "later": {"a": 1}}]}
    host.update(kept, name="Again")                  # removed there, changed here: it stays
    assert [e["name"] for e in read()["instances"]] == ["Leak test", "Mine", "Again"]
    assert read()["instances"][2] == {**other, "name": "Again"}


def test_an_instances_file_that_cannot_be_read_now_is_not_written_over(
        qapp, make_window, monkeypatch):
    from ferrodac.ui import procedures_host as module
    w = make_window()
    host, pid = _add_pumpdown(w)
    before = open(host.instances_path(), "rb").read()

    def held(path, mode="r", **kw):
        if str(path).endswith("instances.json"):
            raise PermissionError(13, "held", path)
        return open(path, mode, **kw)
    monkeypatch.setattr(module, "open", held, raising=False)
    host.update(pid, name="Mine")
    monkeypatch.undo()
    assert open(host.instances_path(), "rb").read() == before
    host.update(pid, heading="Runs")                 # and both changes go with the next save
    with open(host.instances_path(), encoding="utf-8") as fh:
        e = json.load(fh)["instances"][0]
    assert (e["name"], e["heading"]) == ("Mine", "Runs")
