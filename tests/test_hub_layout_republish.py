"""A hub project's shared layout is republished only when THIS bench changed it.

Two real offscreen windows (two benches) share one hub project through a fake hub
that merges project records LWW and fans each taken record out to every bench, the
way the Projects channel does. Before the 1.4.x patch every layout autosave — a
device's ports re-emitted, the app closing — rewrote the named layout from the
bench's in-memory dashboard and bump-published the whole record, so a bench that
had not touched the layout put its stale copy back over a colleague's chart rename
at version+1, without anyone doing anything.
"""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.net import convert                              # noqa: E402

PID = "h1"


def _pump(qapp, cond, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


class _ProjectsHub:
    """The hub's project table in miniature: a publish is taken when its version
    is higher (or the same version over a tombstone); a taken record is queued for
    every bench (the WatchProjects fan-out, echo included) until ``deliver()``."""

    def __init__(self):
        self.record: "dict | None" = None
        self.benches: list = []
        self.published: dict = {}               # bench -> [record, …] it sent
        self._outbox: list = []

    def attach(self, w):
        self.benches.append(w)
        self.published[w] = []
        w.hub.publish_project = lambda rec, w=w: self.publish(w, rec)

    def publish(self, sender, rec):
        if sender is not None:
            self.published[sender].append(rec)
        wire = convert.project_to_proto(rec)    # through the wire, as the app sends it
        cur = self.record
        if cur is not None and wire.version <= cur["version"]:
            return False                        # stale/duplicate: nothing fanned out
        self.record = convert.project_from_proto(wire)
        self._outbox.append(self.record)
        return True

    def deliver(self):
        while self._outbox:
            rec = self._outbox.pop(0)
            for w in self.benches:
                w.hub._on_project_gui(json.loads(json.dumps(rec)))


def _port_re_emit(qapp, w):
    """A device's ports re-emitted (ports_changed) — and the autosave it schedules
    has really run (the 1.5 s debounce timer fired)."""
    fired: list = []
    w._autosave_timer.timeout.connect(lambda: fired.append(1))
    w.dashboard._emit_ports()
    assert _pump(qapp, lambda: bool(fired))


def _chart(w):
    return w.dashboard.panel(w.dashboard.default_sink_id)


def _rename_chart(w, title):
    """What the panel config dialog does on OK: retitle, then ports_changed."""
    panel = _chart(w)
    panel.title = title
    w.dashboard._emit_ports()


def _layout_on_disk(w, name="Default"):
    p = w._project_mgr.get(PID)
    with open(p.layout_path(name), encoding="utf-8") as fh:
        return json.load(fh)["layout"]


def _titles(layout):
    return sorted(e["title"] for e in layout["panels"])


@pytest.mark.ui
def test_a_bench_without_a_layout_change_does_not_republish_over_a_colleague(
        qapp, make_window):
    a, b = make_window(), make_window()
    hub = _ProjectsHub()
    hub.attach(a)
    hub.attach(b)
    hub.publish(None, {"id": PID, "name": "Shared", "version": 1, "deleted": False,
                       "sources": [], "windows": [], "layouts": {}})
    hub.deliver()
    # A opens the project: a brand-new "Default" layout with one chart, shared by
    # A's next autosave
    a._switch_project(PID)
    a._do_autosave()
    assert len(hub.published[a]) == 1 and hub.record["version"] == 2
    hub.deliver()
    # B opens the same project: it loads A's Default layout, publishing nothing
    b._switch_project(PID)
    assert b._active_layout_path == b._project_mgr.get(PID).layout_path("Default")
    title0 = _chart(b).title
    _port_re_emit(qapp, b)                       # B's devices come up
    assert hub.published[b] == []
    # A renames the chart; the record (v3) reaches B, whose OPEN dashboard is not
    # reloaded — B's in-memory layout is now stale
    _rename_chart(a, "Pressure (A)")
    a._do_autosave()
    assert hub.record["version"] == 3
    hub.deliver()
    assert _titles(_layout_on_disk(b)) == ["Pressure (A)"]
    assert _chart(b).title == title0             # stale in memory
    # A's own echo changes nothing on A: no second publish
    a._do_autosave()
    assert len(hub.published[a]) == 2
    # B does nothing to the layout: a port re-emit and the app-close autosave must
    # neither publish nor write B's stale copy over A's rename on B's disk
    _port_re_emit(qapp, b)
    b._do_autosave()                             # what closeEvent runs
    assert hub.published[b] == []
    assert hub.record["version"] == 3
    assert _titles(json.loads(hub.record["layouts"]["Default"])["layout"]) == \
        ["Pressure (A)"]
    assert _titles(_layout_on_disk(b)) == ["Pressure (A)"]
    # B leaves the project and comes back (the restart path: its working session is
    # restored and the open named layout re-linked) — still nothing to publish
    home = next(q.id for q in b._project_mgr.projects() if q.id != PID)
    b._switch_project(home)
    b._switch_project(PID)
    assert b._active_layout_path == b._project_mgr.get(PID).layout_path("Default")
    _port_re_emit(qapp, b)
    assert hub.published[b] == []
    assert _titles(_layout_on_disk(b)) == ["Pressure (A)"]
    # an unrelated hub-project edit on B (a bookmark) now publishes A's layout,
    # not B's stale one
    p = b._project_mgr.get(PID)
    p.add_window("w1", 1.0, 2.0)
    b._republish_active_if_hub()
    assert _titles(json.loads(hub.published[b][-1]["layouts"]["Default"])["layout"]) \
        == ["Pressure (A)"]
    # a REAL layout change on B still goes out at once
    _rename_chart(b, "Pressure (B)")
    b._do_autosave()
    assert _titles(json.loads(hub.published[b][-1]["layouts"]["Default"])["layout"]) \
        == ["Pressure (B)"]


@pytest.mark.ui
def test_a_solo_project_layout_is_written_after_a_change_only(qapp, make_window):
    """A solo project (no hub record, no git remote) has nobody to share with, so its
    named layout keeps this bench's arrangement, window and devices (Q-A6) — but it
    is written only after a content change or a change of the arrangement, no
    longer on every autosave (1.4.2), and a missing file comes back at the next such
    write, not at a bare autosave."""
    import os
    import time as _time
    from ferrodac.core import arrangement as A
    w = make_window()
    w.show()
    p = w._project_mgr.active
    assert not A.has_colleagues(p)
    path = p.layout_path("Overview")
    w._write_session(path)
    w._active_layout_path = path
    w._layout_baseline = w._layout_content_key()
    w._autosave_on = True
    before = os.stat(path).st_mtime_ns
    _time.sleep(0.02)
    w._do_autosave()                             # nothing changed: nothing written
    assert os.stat(path).st_mtime_ns == before
    os.remove(path)
    w._do_autosave()
    assert not os.path.exists(path)              # …not even a missing file
    w.dashboard.add_panel("numeric", title="Added")     # a content change: written
    w._autosave_timer.stop()
    w._do_autosave()
    assert os.path.exists(path)
    data = json.load(open(path, encoding="utf-8"))
    assert "geometry" in data["dock"] and "window" in data["dock"]   # this bench's
    assert A.diff(data["arrangement"], w._arranger.tree()) == []
    os.remove(path)                              # an arrangement change: written
    t = w._arranger.tree()
    root = t["areas"]["top"]["node"]
    root["sizes"] = [0.7, 0.3] if len(root["sizes"]) == 2 else root["sizes"]
    w._arranger.apply(t)
    w._arranger.first_pass()
    w._do_autosave()
    assert os.path.exists(path)
    assert json.load(open(path, encoding="utf-8"))["arrangement"]["areas"]["top"][
        "node"]["sizes"] == [0.7, 0.3]


def test_canonical_layout_ignores_the_window_derived_dock_blob():
    from ferrodac.ui.app import MainWindow
    canon = MainWindow._canonical_layout
    a = {"panels": [{"id": "g1", "kind": "group", "title": "G",
                     "state": {"dock": "AAAA"}},
                    {"id": "c1", "kind": "chart", "title": "T", "group": "g1",
                     "state": {"ylabel": "p"}}],
         "routes": {"x/y": ["c1"]}, "default_sink": "c1"}
    b = json.loads(json.dumps(a))
    b["panels"][0]["state"]["dock"] = "BBBB"     # the window was resized
    b = {k: b[k] for k in reversed(list(b))}     # key order does not matter
    assert canon(a) == canon(b) is not None
    b["panels"][1]["title"] = "T2"               # a rename does
    assert canon(a) != canon(b)
    assert canon(None) is None


@pytest.mark.ui
def test_layout_verbs_on_a_hub_project_publish_at_once(qapp, make_window):
    """Duplicating, renaming or deleting a named layout of a hub project changes the
    shared record: they publish themselves now (they used to ride the next
    unconditional autosave republish, which no longer happens without a change)."""
    w = make_window()
    hub = _ProjectsHub()
    hub.attach(w)
    hub.publish(None, {"id": PID, "name": "Shared", "version": 1, "deleted": False,
                       "sources": [], "windows": [], "layouts": {}})
    hub.deliver()
    w._switch_project(PID)
    w._do_autosave()                             # Default goes up (v2)
    hub.deliver()
    p = w._project_mgr.get(PID)
    w._navigator_edit("duplicate_layout", {"path": p.layout_path("Default")})
    assert len(hub.published[w]) == 2
    assert sorted(hub.published[w][-1]["layouts"]) == sorted(p.layouts())
    hub.deliver()
    extra = next(n for n in p.layouts() if n != "Default")
    w._confirm = lambda _t: True
    w._navigator_edit("delete_layout", {"path": p.layout_path(extra)})
    assert len(hub.published[w]) == 3
    assert sorted(hub.published[w][-1]["layouts"]) == ["Default"]


def _session_on_disk(w, name):
    p = w._project_mgr.get(PID)
    with open(p.layout_path(name), encoding="utf-8") as fh:
        return json.load(fh)


def _dock(w, pid):
    return w.workspace._docks[w.dashboard.panel(pid)]


def _shared_project(w, layouts=None):
    """``w`` on hub project PID (v1 carrying ``layouts``), through the fake hub."""
    hub = _ProjectsHub()
    hub.attach(w)
    hub.publish(None, {"id": PID, "name": "Shared", "version": 1, "deleted": False,
                       "sources": [], "windows": [], "layouts": layouts or {}})
    hub.deliver()
    w._switch_project(PID)
    return hub


@pytest.mark.ui
def test_an_arrangement_change_stays_on_this_bench_without_a_write_or_a_republish(
        qapp, make_window):
    """Tabbing two charts (a gesture in Edit layout) changes no layout CONTENT and is
    this bench's own until it is shared on purpose (DESIGN §8.5.3, §8.5.6): this
    bench's arrangement store holds it as ``local``, the shared file's bytes stay as
    they were (1.4.2 rewrote them with this bench's blob: bug b), nothing is
    republished, the arrangement chip is lit, and reopening the layout after another
    one shows it tabbed."""
    from ferrodac.core import arrangement as A
    w = make_window()
    hub = _shared_project(w)
    c1 = w.dashboard.default_sink_id
    c2 = w.dashboard.add_panel("chart")
    w._do_autosave()                             # Default (two charts) goes up
    hub.deliver()
    sent = len(hub.published[w])
    p = w._project_mgr.get(PID)
    w._write_session(p.layout_path("Other"))     # untabbed
    raw = open(p.layout_path("Default"), "rb").read()
    w.edit_action.setChecked(True)               # Edit layout: the user tabs them
    w.workspace.tabifyDockWidget(_dock(w, c1), _dock(w, c2))
    _pump(qapp, lambda: False, 0.05)
    w.edit_action.setChecked(False)
    w._do_autosave()                             # what closeEvent runs
    assert len(hub.published[w]) == sent         # an arrangement is not republished…
    assert open(p.layout_path("Default"), "rb").read() == raw   # …nor written there
    mine = w._arrangement_store().local("Default")
    assert mine is not None and any("tabs" in str(a) for a in mine["areas"].values())
    assert A.diff(mine, w._arranger.tree()) == []
    assert w._arr_actions.refresh()["state"] == "changed"     # the chip is lit (14c)
    assert w._arr_actions.chip.text() == "Arrangement changed here"
    w._open_layout(p.layout_path("Other"))
    assert _dock(w, c2) not in w.workspace.tabifiedDockWidgets(_dock(w, c1))
    w._open_layout(p.layout_path("Default"))
    assert _dock(w, c2) in w.workspace.tabifiedDockWidgets(_dock(w, c1))
    assert len(hub.published[w]) == sent
    assert open(p.layout_path("Default"), "rb").read() == raw


@pytest.mark.ui
def test_an_older_hub_layout_file_is_not_rewritten_without_a_content_change(
        qapp, make_window):
    """A named layout an older version wrote loads into a dashboard whose layout
    reads differently (the import fills in what the file lacked). 1.4.2 rewrote it
    at the next autosave (unpublished, but git carried it, and a colleague whose
    note held the file as it was then read "changed elsewhere"); since 1.4.3 a file
    is written only after a content change (bug b, DESIGN §8.5.7): its bytes stay,
    and nothing is published. A colleague's version that lands in it later is left
    alone as well."""
    old = {"version": 1, "layout": {"panels": [{"id": "chart-1", "kind": "chart",
                                                "title": "Old chart"}]}}
    w = make_window()
    hub = _shared_project(w, {"Default": json.dumps(old)})
    p = w._project_mgr.get(PID)
    assert w._active_layout_path == p.layout_path("Default")
    assert w.dashboard.export_layout() != old["layout"]   # the import filled it in
    raw = open(p.layout_path("Default"), "rb").read()
    w._do_autosave()
    assert hub.published[w] == []
    assert open(p.layout_path("Default"), "rb").read() == raw
    theirs = {"version": 1, "layout": {"panels": [{"id": "chart-1", "kind": "chart",
                                                   "title": "Their chart"}]}}
    hub.publish(None, {**hub.record, "version": 2,
                       "layouts": {"Default": json.dumps(theirs)}})
    hub.deliver()
    w._do_autosave()
    assert _session_on_disk(w, "Default") == theirs
    assert hub.published[w] == []
