"""A hub project's dashboard is bound to a shared named layout (bug #20, cause 1).

User report (2026-12-14): chart names are not saved, loaded or synced when several
people share a project. 1.4.1 kept a hub project's dashboard in this machine's
working.json whenever no named layout was bound to it — after sharing a local
project (the binding stayed on the folder left behind, or there was no named
layout at all), after deleting the open layout — so its chart names never reached
anyone. And reopening the project restored this machine's working.json over the
shared layout, so a colleague's chart name never appeared here either.

Now the dashboard of a hub project is always bound to one of its shared layouts:
sharing a project moves (or makes) the binding, a restart finds it, an unbound
session from an older version is bound on the next open (to the layout holding
the same content, else a new one — nobody's layout is overwritten), and the
working session notes what the shared file held when this machine last loaded or
wrote it (``shared_layout_base``, core.layoutbase), so a reopen shows a
colleague's newer version and keeps this bench's own unpublished change.

The end-to-end test runs the #20 repro with two real offscreen windows (two
benches with their own data roots) and a fake hub that merges project records LWW
and fans them out, the way the Projects channel does.
"""

from __future__ import annotations

import glob
import json
import os
import time
import types

import pytest

from ferrodac.core.layoutbase import BASE_KEY, base_note, read_base
from ferrodac.core.projects import canonical_layout

PID = "h1"
#: what a layout file and a record's layout blob hold — 1.4.1 reads (and writes)
#: exactly the first four; the per-machine keys stay in working.json. 1.4.3 adds
#: the layout's shared arrangement and the channels' order at the top level (DESIGN
#: §8.5.4, §8.5.9), which every older version ignores
SHARED_KEYS = {"version", "devices", "layout", "dock", "arrangement", "panel_order"}


def _layout(title, pid="chart-1"):
    return {"panels": [{"id": pid, "kind": "chart", "title": title}]}


# -- the rig ----------------------------------------------------------------------
pytest.importorskip("qtpy")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")


def _pump(qapp, cond=lambda: False, timeout=0.3):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _inert():
    return types.SimpleNamespace(request_stop=lambda: None,
                                 join_worker=lambda timeout=None: True)


class _ProjectsHub:
    """The hub's project table in miniature: a publish is taken when its version
    is higher than the record's; a taken record is queued for every attached
    bench (the WatchProjects fan-out, echo included) until ``deliver()``.
    ``snapshot(w)`` is what a (re)connect sends one bench: the current record."""

    def __init__(self):
        self.record: "dict | None" = None
        self.benches: list = []
        self.published: dict = {}
        self._outbox: list = []

    def attach(self, w):
        from ferrodac.net import convert
        w.hub._viewer = _inert()                 # the hub looks connected
        w.hub._intake = None                     # records are taken in at once: the way
        #                                          without git, whenever a commit is done
        self.benches.append(w)
        self.published[w] = []

        def publish(rec, w=w):
            self.published[w].append(rec)
            wire = convert.project_to_proto(rec)     # through the wire
            if self.record is not None and wire.version <= self.record["version"]:
                return False
            self.record = convert.project_from_proto(wire)
            self._outbox.append(self.record)
            return True
        w.hub.publish_project = publish

    def deliver(self):
        while self._outbox:
            rec = self._outbox.pop(0)
            for w in self.benches:
                w.hub._on_project_gui(json.loads(json.dumps(rec)))

    def snapshot(self, w):
        w.hub._on_project_gui(json.loads(json.dumps(self.record)))

    def titles(self, name="Default"):
        """The chart titles of the record's layout ``name``; None when the record
        does not carry it."""
        blob = ((self.record or {}).get("layouts") or {}).get(name)
        return _titles(json.loads(blob)["layout"]) if blob else None


def _titles(layout):
    return [e.get("title") for e in layout.get("panels", []) if e.get("kind") == "chart"]


def _shown(w):
    return [p.title for p in w.dashboard.panels() if p.kind == "chart"]


def _rename_chart(w, title):
    """What the panel config dialog does on OK: retitle, then ports_changed."""
    panel = next(p for p in w.dashboard.panels() if p.kind == "chart")
    panel.title = title
    w.dashboard._emit_ports()


def _autosave(w):
    w._do_autosave()
    w._autosave_timer.stop()


def _start(qapp, make_window, app_dir, hub=None):
    """A bench started on ``app_dir`` (its saved session restored)."""
    w = make_window(app_dir=app_dir)
    assert _pump(qapp, lambda: w._autosave_on, timeout=5.0)
    if hub is not None:
        hub.attach(w)
    return w


def _restart(qapp, make_window, w, app_dir, hub):
    """Quit ``w`` the way the app does (its close autosave), start it again and let
    the hub's (re)connect snapshot reach it."""
    hub.benches.remove(w)
    w.close()
    _pump(qapp)
    w2 = _start(qapp, make_window, app_dir, hub)
    hub.snapshot(w2)
    _pump(qapp)
    return w2


def _wait_tasks(w, qapp, timeout=10.0):
    _pump(qapp, lambda: not (w._tasks.active() or w._git_ops.busy()), timeout)


def _home(w):
    """Another project of ``w`` to switch to (made when the shared one is its only
    project: sharing your only local project moves it to the hub)."""
    others = [q.id for q in w._project_mgr.projects() if q.id != w._shared_id]
    if others:
        return others[0]
    return w._project_mgr.track(os.path.join(w._app_dir(), "projects", "Home"),
                                "Home").id


def _reopen(w):
    """Leave the shared project and open it again."""
    w._switch_project(_home(w))
    w._switch_project(w._shared_id)


def _bound(w):
    p = w._project_mgr.active
    return (w._active_layout_path
            and os.path.dirname(os.path.abspath(w._active_layout_path))
            == os.path.abspath(p.layouts_dir)
            and os.path.splitext(os.path.basename(w._active_layout_path))[0])


# -- #20, end to end -----------------------------------------------------------------
@pytest.mark.ui
def test_a_chart_name_reaches_the_colleague_and_survives_restarts(
        qapp, make_window, tmp_path):
    """Bench A shares its only project (the Default it started with, no named
    layout) and renames its chart; bench B opens the project and sees the name;
    each rename reaches the other bench when it reopens the project; a restart of
    either keeps the name, and an edit after the restart still goes out."""
    hub = _ProjectsHub()
    a_dir, b_dir = tmp_path / "A", tmp_path / "B"
    a = _start(qapp, make_window, a_dir, hub)
    local = a._project_mgr.active
    assert not local.is_hub and local.layouts() == []           # the startup state
    _rename_chart(a, "Pressure")
    a._share_project(local.id)
    _wait_tasks(a, qapp)
    a._shared_id = pid = local.id
    # the shared record carries the dashboard, as a named layout
    assert hub.record is not None and hub.titles() == ["Pressure"]
    assert a._project_mgr.active.is_hub and _bound(a) == "Default"
    hub.deliver()

    _rename_chart(a, "Pressure (A)")
    _autosave(a)
    assert hub.titles() == ["Pressure (A)"]
    hub.deliver()

    b = _start(qapp, make_window, b_dir, hub)
    b._shared_id = pid
    hub.snapshot(b)
    b._switch_project(pid)
    assert _shown(b) == ["Pressure (A)"] and _bound(b) == "Default"

    # A renames again while B has the project open; B reopens it and sees it
    _rename_chart(a, "Pressure (A2)")
    _autosave(a)
    hub.deliver()
    _reopen(b)
    assert _shown(b) == ["Pressure (A2)"]
    assert _kept_aside(b._project_mgr.active) == []   # B only loaded what it showed
    n_b = len(hub.published[b])
    _autosave(b)                                  # nothing changed on B: nothing goes out
    assert len(hub.published[b]) == n_b and hub.titles() == ["Pressure (A2)"]

    # …and the other way round
    _rename_chart(b, "Pressure (B)")
    _autosave(b)
    assert hub.titles() == ["Pressure (B)"]
    hub.deliver()
    _reopen(a)
    assert _shown(a) == ["Pressure (B)"]

    # restarts keep it, and the project stays bound to its shared layout
    a = _restart(qapp, make_window, a, a_dir, hub)
    a._shared_id = pid
    assert a._project_mgr.active.id == pid and a._project_mgr.active.is_hub
    assert _shown(a) == ["Pressure (B)"] and _bound(a) == "Default"
    b = _restart(qapp, make_window, b, b_dir, hub)
    b._shared_id = pid
    assert _shown(b) == ["Pressure (B)"] and _bound(b) == "Default"

    # an edit after a restart still goes out; one that reached B's disk while B
    # was open is shown when B starts again (one made while B is CLOSED:
    # test_a_rename_made_while_the_app_was_closed_shows_once_the_hub_delivers_it)
    _rename_chart(a, "Pressure (A3)")
    _autosave(a)
    assert hub.titles() == ["Pressure (A3)"]
    hub.deliver()                                 # reaches B's disk while B is open
    b = _restart(qapp, make_window, b, b_dir, hub)
    b._shared_id = pid
    assert _shown(b) == ["Pressure (A3)"]
    assert hub.titles() == ["Pressure (A3)"]      # B's quit did not put its copy back

    # the shared files are what 1.4.1 reads; the note stays in this machine's
    # working session
    blob = json.loads(hub.record["layouts"]["Default"])
    assert set(blob) <= SHARED_KEYS
    for w in (a, b):
        p = w._project_mgr.active
        with open(p.layout_path("Default"), encoding="utf-8") as fh:
            assert set(json.load(fh)) <= SHARED_KEYS
        w._do_autosave()
        with open(p.working_path, encoding="utf-8") as fh:
            working = json.load(fh)
        assert working["active_layout"] == "Default"
        assert read_base(working, "Default") is not None


@pytest.mark.ui
def test_sharing_your_only_project_then_restarting_lands_on_the_hub_copy(
        qapp, make_window, tmp_path):
    """Share the only local project there is, rename, restart: the app opens the
    hub copy (not the folder left behind, which never publishes), bound to its
    shared layout, with the name; an edit after the restart goes out."""
    hub = _ProjectsHub()
    a_dir = tmp_path / "A"
    a = _start(qapp, make_window, a_dir, hub)
    pid = a._project_mgr.active.id
    a._share_project(pid)
    _wait_tasks(a, qapp)
    hub.deliver()
    _rename_chart(a, "Flow")
    _autosave(a)
    a._shared_id = pid
    a = _restart(qapp, make_window, a, a_dir, hub)
    mgr = a._project_mgr
    assert [q.id for q in mgr.projects()] == [pid]           # nothing re-adopted
    assert mgr.active.is_hub and _bound(a) == "Default" and _shown(a) == ["Flow"]
    _rename_chart(a, "Flow 2")
    _autosave(a)
    assert hub.titles() == ["Flow 2"]


@pytest.mark.ui
def test_sharing_moves_the_binding_to_the_hub_copy(qapp, make_window, tmp_path):
    """A local project with its Default layout open is shared: from then on the
    dashboard autosaves into the hub copy's layout (which the record carries), not
    into the folder left behind."""
    hub = _ProjectsHub()
    a = _start(qapp, make_window, tmp_path / "A", hub)
    local = a._project_mgr.track(str(tmp_path / "proj"), "Bench")
    a._switch_project(local.id)                   # a brand-new project: Default, open
    _rename_chart(a, "Before")
    _autosave(a)
    old_file = local.layout_path("Default")
    a._share_project(local.id)
    _wait_tasks(a, qapp)
    hub.deliver()
    hp = a._project_mgr.active
    assert hp.is_hub and a._active_layout_path == hp.layout_path("Default")
    assert hub.titles() == ["Before"]
    _rename_chart(a, "After")
    _autosave(a)
    assert hub.titles() == ["After"]
    with open(hp.layout_path("Default"), encoding="utf-8") as fh:
        assert _titles(json.load(fh)["layout"]) == ["After"]
    with open(old_file, encoding="utf-8") as fh:  # the backup folder is left alone
        assert _titles(json.load(fh)["layout"]) == ["Before"]
    with open(hp.working_path, encoding="utf-8") as fh:
        assert json.load(fh)["active_layout"] == "Default"


@pytest.mark.ui
def test_sharing_a_project_that_is_not_open_carries_its_working_layout(
        qapp, make_window, tmp_path):
    """A local project that is not the open one and has no named layout: its
    working session becomes its shared "Default", and opening the hub copy shows
    it, bound."""
    hub = _ProjectsHub()
    a = _start(qapp, make_window, tmp_path / "A", hub)
    local = a._project_mgr.track(str(tmp_path / "proj"), "Other")
    with open(local.working_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "devices": [], "dock": {}, "active_layout": None,
                   "layout": _layout("Chamber")}, fh)
    a._share_project(local.id)
    _wait_tasks(a, qapp)
    assert hub.titles() == ["Chamber"]
    hub.deliver()
    a._switch_project(local.id)
    assert _shown(a) == ["Chamber"] and _bound(a) == "Default"


# -- what older versions left unbound ---------------------------------------------------
def _hub_project(qapp, make_window, tmp_path, layouts):
    """A bench with hub project PID (v1 carrying ``layouts``, name -> layout) in
    its cache, not opened yet."""
    hub = _ProjectsHub()
    w = _start(qapp, make_window, tmp_path / "A", hub)
    w._shared_id = PID
    hub._outbox.append({"id": PID, "name": "Shared", "version": 1, "deleted": False,
                        "sources": [], "windows": [], "git_remote": "",
                        "layouts": {n: json.dumps({"version": 1, "devices": [],
                                                   "dock": {}, "layout": lay})
                                    for n, lay in layouts.items()}})
    hub.record = hub._outbox[0]
    hub.deliver()
    return w, hub, w._project_mgr.get(PID)


def _put_working(p, layout, active=None, note=None):
    data = {"version": 1, "devices": [], "dock": {}, "layout": layout,
            "active_layout": active}
    if note is not None:
        data[BASE_KEY] = note
    with open(p.working_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def _on_disk(p, name):
    with open(p.layout_path(name), encoding="utf-8") as fh:
        return _titles(json.load(fh)["layout"])


@pytest.mark.ui
def test_an_unbound_session_of_a_project_without_layouts_becomes_a_shared_layout(
        qapp, make_window, tmp_path):
    """1.4.1 shared a project without a named layout: the hub copy has only this
    machine's working.json. Opening it makes that a shared layout at once, named
    after this bench (never "Default": a colleague's bench may have published one
    this cache has not seen yet), and the status bar says how colleagues get it."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {})
    _put_working(p, _layout("Mine"))
    w._switch_project(PID)
    name = _bound(w)
    assert _shown(w) == ["Mine"] and name and name.startswith("Working_layout")
    assert hub.titles(name) == ["Mine"] and p.layouts() == [name]
    msg = w.statusBar().currentMessage()
    assert f"“{name}”" in msg and "colleagues open it under Layouts" in msg


@pytest.mark.ui
def test_an_unbound_session_is_bound_to_the_layout_holding_the_same_content(
        qapp, make_window, tmp_path):
    w, hub, p = _hub_project(qapp, make_window, tmp_path,
                             {"Alpha": _layout("A"), "Main": _layout("Mine")})
    _put_working(p, _layout("Mine"))
    w._switch_project(PID)
    assert _bound(w) == "Main" and hub.published[w] == []       # nothing new to say


@pytest.mark.ui
def test_an_unbound_session_unlike_every_layout_is_shared_as_a_new_one(
        qapp, make_window, tmp_path):
    """The session differs from every shared layout (1.4.1 kept renaming the
    charts of a shared project in working.json only): it becomes a NEW shared
    layout named after this bench; the colleagues' layout is not overwritten."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    _put_working(p, _layout("Mine"))
    w._switch_project(PID)
    name = _bound(w)
    assert name and name.startswith("Working_layout") and _shown(w) == ["Mine"]
    assert hub.titles(name) == ["Mine"] and hub.titles("Main") == ["Theirs"]
    assert _on_disk(p, "Main") == ["Theirs"]


@pytest.mark.ui
def test_a_hub_project_without_a_working_session_starts_bound(
        qapp, make_window, tmp_path):
    """The app starts on a hub project with no working session here: its first
    shared layout is opened and bound (1.4.1 left the dashboard unbound)."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    w._switch_project(PID)
    hub.benches.remove(w)
    w.close()
    _pump(qapp)
    os.remove(p.working_path)
    w2 = _start(qapp, make_window, tmp_path / "A")
    assert w2._project_mgr.active.id == PID
    assert _bound(w2) == "Main" and _shown(w2) == ["Theirs"]


# -- the reopen: which copy is shown ----------------------------------------------------
def _note(stem, shared, here, wrote=False):
    """The note a reopen finds: this machine last loaded ``shared`` (a colleague's)
    into the layout ``stem`` while it showed ``here`` — or wrote it (``wrote``)."""
    return base_note(stem, canonical_layout(shared), canonical_layout(here), wrote=wrote)


def _kept_aside(p):
    return glob.glob(os.path.join(os.path.dirname(p.path), f"{p.id}.working-*.json"))


@pytest.mark.ui
def test_a_colleagues_newer_layout_is_shown_on_reopen(qapp, make_window, tmp_path):
    """The shared file changed since this machine last had it (a record or a git
    pull), and the session did not: the colleague's layout is shown, inside this
    machine's session, and nothing is published or kept aside."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    base_l = _layout("Base")
    _put_working(p, base_l, "Main", _note("Main", base_l, base_l))
    w._switch_project(PID)
    assert _shown(w) == ["Theirs"] and _bound(w) == "Main"
    _autosave(w)
    assert hub.published[w] == [] and _kept_aside(p) == []
    assert _on_disk(p, "Main") == ["Theirs"]


@pytest.mark.ui
def test_a_change_made_here_is_kept_and_goes_out(qapp, make_window, tmp_path):
    """The session holds a change the shared file never got (made inside the
    autosave debounce before a switch, or a failed write), and nobody changed the
    file: the session is shown and its change is published."""
    base_l = _layout("Base")
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": base_l})
    _put_working(p, _layout("Mine"), "Main", _note("Main", base_l, base_l))
    w._switch_project(PID)
    assert _shown(w) == ["Mine"] and _bound(w) == "Main"
    _autosave(w)
    assert hub.titles("Main") == ["Mine"] and _on_disk(p, "Main") == ["Mine"]


@pytest.mark.ui
@pytest.mark.parametrize("note", [True, False], ids=["both-changed", "no-note"])
def test_a_session_that_cannot_be_dated_is_kept_aside(qapp, make_window, tmp_path,
                                                      note):
    """Both copies changed (or a 1.4.1 session without a note differs from the
    shared file): the shared one is shown — the newer publish — and this
    machine's session is kept, byte for byte, beside the cache folder (never in
    the project's files or history). Nothing is published over the colleague's."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    base_l = _layout("Base")
    _put_working(p, _layout("Mine"), "Main",
                 _note("Main", base_l, base_l) if note else None)
    with open(p.working_path, "rb") as fh:
        before = fh.read()
    w._switch_project(PID)
    assert _shown(w) == ["Theirs"]
    kept = _kept_aside(p)
    assert len(kept) == 1
    with open(kept[0], "rb") as fh:
        assert fh.read() == before
    assert not kept[0].startswith(p.path + os.sep)
    # the status bar names the copy and its folder (a full path is cut off there)
    msg = w.statusBar().currentMessage()
    assert f"hub_cache/{os.path.basename(kept[0])}" in msg
    assert os.path.dirname(kept[0]) not in msg
    _autosave(w)
    assert hub.published[w] == [] and _on_disk(p, "Main") == ["Theirs"]


@pytest.mark.ui
def test_a_local_project_still_restores_its_session(qapp, make_window, tmp_path):
    """Only a hub project's shared layout wins a reopen: a local project's session
    is restored as before, also when its named layout differs."""
    w = _start(qapp, make_window, tmp_path / "A")
    p = w._project_mgr.track(str(tmp_path / "proj"), "Local")
    os.makedirs(p.layouts_dir, exist_ok=True)
    with open(p.layout_path("Main"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "devices": [], "dock": {}, "layout": _layout("File")}, fh)
    _put_working(p, _layout("Session"), "Main")
    w._shared_id = p.id
    w._switch_project(p.id)
    assert _shown(w) == ["Session"] and _bound(w) == "Main"
    w._switch_project(_home(w))
    _put_working(p, _layout("Session"))                       # unbound: stays unbound
    w._switch_project(p.id)
    assert _bound(w) is None and p.layouts() == ["Main"]


# -- a rename inside the autosave debounce -------------------------------------------
@pytest.mark.ui
def test_a_rename_just_before_a_project_switch_goes_out(qapp, make_window, tmp_path):
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    w._switch_project(PID)
    _rename_chart(w, "Renamed")
    assert _pump(qapp, w._autosave_timer.isActive)   # the autosave is debouncing
    w._switch_project(_home(w))
    assert hub.titles("Main") == ["Renamed"] and _on_disk(p, "Main") == ["Renamed"]


# -- a colleague's rename made while this app was closed ------------------------------
def _share_and_open_on_b(qapp, make_window, tmp_path, hub, title):
    """A shares its startup project with the chart named ``title``; B opens it."""
    a = _start(qapp, make_window, tmp_path / "A", hub)
    local = a._project_mgr.active
    _rename_chart(a, title)
    a._share_project(local.id)
    _wait_tasks(a, qapp)
    a._shared_id = pid = local.id
    hub.deliver()
    b = _start(qapp, make_window, tmp_path / "B", hub)
    b._shared_id = pid
    hub.snapshot(b)
    b._switch_project(pid)
    assert _shown(b) == [title]
    return a, b


def _quit(qapp, w, hub):
    hub.benches.remove(w)
    w.close()
    _pump(qapp)


@pytest.mark.ui
def test_a_rename_made_while_the_app_was_closed_shows_once_the_hub_delivers_it(
        qapp, make_window, tmp_path):
    """B is closed while A renames the chart. B starts: its session is restored
    from the cache BEFORE the hub link is up (as in the app), then the hub's
    record brings A's name — B shows it at once, and B's next edit keeps it."""
    hub = _ProjectsHub()
    a, b = _share_and_open_on_b(qapp, make_window, tmp_path, hub, "Pressure")
    _quit(qapp, b, hub)
    _rename_chart(a, "Pressure NEW")
    _autosave(a)
    hub.deliver()
    b = _start(qapp, make_window, tmp_path / "B", hub)      # restored from the cache
    b._shared_id = a._shared_id
    assert _shown(b) == ["Pressure"]
    hub.snapshot(b)                                         # …then the hub connects
    _pump(qapp)
    assert _shown(b) == ["Pressure NEW"]
    assert "changed on another bench" in b.statusBar().currentMessage()
    b.dashboard.add_panel("chart")                          # B's next edit
    _autosave(b)
    assert hub.titles() == ["Pressure NEW", "Chart 2"]
    hub.deliver()
    _reopen(a)
    assert _shown(a) == ["Pressure NEW", "Chart 2"]


@pytest.mark.ui
def test_an_edit_made_before_the_hub_delivers_is_not_replaced(
        qapp, make_window, tmp_path):
    """The catch-up is once, and only for an unchanged dashboard: a chart renamed
    here before the hub's record arrived stays on screen (the colleague's version
    shows at the next reopen — 1.4.3 brings it live)."""
    hub = _ProjectsHub()
    a, b = _share_and_open_on_b(qapp, make_window, tmp_path, hub, "Pressure")
    _quit(qapp, b, hub)
    _rename_chart(a, "Pressure NEW")
    _autosave(a)
    hub.deliver()
    b = _start(qapp, make_window, tmp_path / "B", hub)
    _rename_chart(b, "Mine")
    hub.snapshot(b)
    _pump(qapp)
    assert _shown(b) == ["Mine"]


# -- a layout file that cannot be read or imported ------------------------------------
@pytest.mark.ui
@pytest.mark.parametrize("case", ["bound", "sibling"])
def test_a_bad_layout_file_never_stops_a_hub_project_opening(
        qapp, make_window, tmp_path, case):
    """A layout file the content check cannot read ("panels": 5 or true — a hand
    edit, a foreign tool) — the bound one, or any other in the project when an
    unbound session is bound: the project opens, this bench's session is shown and
    kept, and the bad file is neither written over nor published."""
    if case == "bound":
        base_l = _layout("Base")
        w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": {"panels": 5}})
        _put_working(p, _layout("Mine"), "Main", _note("Main", base_l, base_l))
    else:
        w, hub, p = _hub_project(qapp, make_window, tmp_path,
                                 {"Bad": {"panels": True}, "Main": _layout("X")})
        _put_working(p, _layout("Mine"))
    w._switch_project(PID)
    assert w._project_mgr.active.id == PID and _shown(w) == ["Mine"]
    _autosave(w)
    assert w.statusBar().currentMessage() != "Layout NOT autosaved — see the log"
    with open(p.working_path, encoding="utf-8") as fh:
        assert _titles(json.load(fh)["layout"]) == ["Mine"]
    if case == "bound":
        assert _bound(w) == "Main" and hub.published[w] == []
        with open(p.layout_path("Main"), encoding="utf-8") as fh:
            assert json.load(fh)["layout"] == {"panels": 5}
    else:
        assert _bound(w).startswith("Working_layout") and _on_disk(p, "Main") == ["X"]


@pytest.mark.ui
@pytest.mark.parametrize("note", [True, False], ids=["both-changed", "no-note"])
def test_a_shared_layout_that_does_not_import_leaves_the_session(
        qapp, make_window, tmp_path, note):
    """The shared version should be shown, but its layout does not import (panels
    as an object — a newer format): this bench's session stays on screen, kept
    aside once (not at every reopen), and nothing is written over the shared file
    or published — before, an empty dashboard went out over it."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path,
                             {"Main": {"panels": {"chart-1": {"kind": "chart"}}}})
    base_l = _layout("Base")
    _rename_chart(w, "Mine")                       # the session as the app writes it
    _put_working(p, w.dashboard.export_layout(), "Main",
                 _note("Main", base_l, base_l) if note else None)
    with open(p.layout_path("Main"), "rb") as fh:
        shared = fh.read()
    w._switch_project(PID)
    assert _shown(w) == ["Mine"] and _bound(w) == "Main"
    assert "could not be shown" in w.statusBar().currentMessage()
    _autosave(w)
    _reopen(w)
    assert _shown(w) == ["Mine"]
    _autosave(w)
    with open(p.working_path, encoding="utf-8") as fh:
        assert _titles(json.load(fh)["layout"]) == ["Mine"]
    with open(p.layout_path("Main"), "rb") as fh:
        assert fh.read() == shared
    assert hub.published[w] == [] and len(_kept_aside(p)) == 1
    # the shared file is tried again at each reopen, but kept aside only once
    assert len(glob.glob(p.layout_path("Main") + ".restore-failed-*")) == 1


@pytest.mark.ui
def test_a_session_that_cannot_be_kept_aside_stays_on_screen(
        qapp, make_window, tmp_path, monkeypatch):
    """The shared version would replace a session nobody else has, and the copy
    of it cannot be written (a full disk, a permissions problem): the session
    stays on screen and in working.json, the shared file is left alone, nothing
    goes out, and the status bar says so."""
    import builtins
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    _put_working(p, _layout("Mine"), "Main", None)           # a 1.4.1 session
    real_open = builtins.open

    def no_copies(file, mode="r", *a, **k):
        if "x" in mode and ".working-" in os.path.basename(str(file)):
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", no_copies)
    w._switch_project(PID)
    monkeypatch.setattr(builtins, "open", real_open)
    assert _shown(w) == ["Mine"] and _kept_aside(p) == []
    assert "could not be saved aside" in w.statusBar().currentMessage()
    _autosave(w)
    with open(p.working_path, encoding="utf-8") as fh:
        assert _titles(json.load(fh)["layout"]) == ["Mine"]
    assert _on_disk(p, "Main") == ["Theirs"] and hub.published[w] == []


# -- the autosave ------------------------------------------------------------------
@pytest.mark.ui
def test_a_working_session_that_cannot_be_written_does_not_hold_back_the_publish(
        qapp, make_window, tmp_path, monkeypatch):
    """working.json cannot be written once (an antivirus or sync lock on Windows)
    right after a rename: the named layout was written, so the rename still goes
    out — before, the publish was skipped and never made up for."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    w._switch_project(PID)
    _autosave(w)
    real = type(w)._write_session
    locked = []

    def flaky(self, path, *, working=False):
        if working and not locked:
            locked.append(path)
            raise PermissionError(13, "locked", path)
        return real(self, path, working=working)
    monkeypatch.setattr(type(w), "_write_session", flaky)
    _rename_chart(w, "Renamed")
    _autosave(w)
    assert locked == [p.working_path]
    _autosave(w)
    assert hub.titles("Main") == ["Renamed"]


@pytest.mark.ui
def test_a_change_found_at_the_startup_restore_is_published_by_itself(
        qapp, make_window, tmp_path):
    """The restart finds a change made here that the shared file never got
    ("changed here"): the restore itself arms the autosave that publishes it —
    not some later, unrelated autosave trigger."""
    base_l = _layout("Base")
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": base_l})
    w._project_mgr.set_active(PID)
    _quit(qapp, w, hub)
    _put_working(p, _layout("Mine"), "Main", _note("Main", base_l, base_l))
    w2 = make_window(app_dir=tmp_path / "A")                 # its restore is queued
    w2.dashboard.ports_changed.disconnect(w2._schedule_autosave)   # (the import's)
    assert _pump(qapp, lambda: w2._autosave_on, timeout=5.0)
    assert _shown(w2) == ["Mine"] and w2._autosave_timer.isActive()


@pytest.mark.ui
def test_a_rename_through_the_local_api_is_saved_and_shared(qapp, make_window, tmp_path):
    """layout.rename_panel (the local API an assistant uses) renames a chart the
    way its ⚙ dialog does: the port label follows, and the autosave that saves
    the name — and shares it, in a hub project — is armed."""
    from ferrodac.ui.appcontrol import build_control_surface
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    w._switch_project(PID)
    _autosave(w)
    real = w._gui_bridge
    w._gui_bridge = types.SimpleNamespace(post_and_wait=lambda fn, **kw: fn())
    surface = build_control_surface(w)
    w._gui_bridge = real
    pid = next(q.panel_id for q in w.dashboard.panels() if q.kind == "chart")
    surface.dispatch("layout.rename_panel", {"panel_id": pid, "title": "Chamber pressure"},
                     scope="control")
    assert _pump(qapp, w._autosave_timer.isActive, timeout=2.0)
    _autosave(w)
    assert hub.titles("Main") == ["Chamber pressure"]
    port = w.dashboard._sinks.get(pid)
    assert port is not None and port.name == "Chamber pressure"


# -- a deleted layout is not brought back ----------------------------------------------
def _colleague_record(hub, p, layouts):
    """A colleague's bench publishes this project with ``layouts`` (name -> the
    file's text), at the next version; delivered."""
    rec = dict(hub.record)
    rec["version"] = rec["version"] + 1
    rec["layouts"] = dict(layouts)
    hub.record = rec
    hub._outbox.append(rec)
    hub.deliver()


@pytest.mark.ui
@pytest.mark.parametrize("how", ["here", "colleague", "colleague-renamed"])
def test_a_deleted_layout_is_not_brought_back(qapp, make_window, tmp_path, monkeypatch,
                                              how):
    """The open layout of a hub project is deleted — here, or by a colleague while
    this bench had it open. It does not come back under another name for
    everyone: the next layout is shown (at once after a delete here), and a
    colleague's rename is followed to the renamed layout."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path,
                             {"Main": _layout("Theirs"), "Other": _layout("O")})
    w._switch_project(PID)
    assert _bound(w) == "Main"
    _autosave(w)
    if how == "here":
        monkeypatch.setattr(w, "_confirm", lambda *a, **k: True)
        w._navigator_edit("delete_layout", {"path": p.layout_path("Main")})
        assert _bound(w) == "Other" and _shown(w) == ["O"]      # at once
        _autosave(w)
        hub.deliver()
    else:
        # the colleague's bench republishes (same files), then deletes or renames Main
        blobs = {}
        for n in p.layouts():
            with open(p.layout_path(n), encoding="utf-8") as fh:
                blobs[n] = fh.read()
        _colleague_record(hub, p, blobs)
        after = {"Other": blobs["Other"]}
        if how == "colleague-renamed":
            after["Chamber"] = blobs["Main"]
        _colleague_record(hub, p, after)
        assert "Main" not in p.layouts()
    _reopen(w)
    _autosave(w)
    want = ["Chamber", "Other"] if how == "colleague-renamed" else ["Other"]
    assert sorted(hub.record["layouts"]) == want and sorted(p.layouts()) == want
    if how == "colleague-renamed":
        assert _bound(w) == "Chamber" and _shown(w) == ["Theirs"]
        assert _kept_aside(p) == []
    else:
        assert _bound(w) == "Other" and _shown(w) == ["O"]


# -- the kept copy -------------------------------------------------------------------
@pytest.mark.ui
def test_opening_a_kept_copy_shares_it_and_never_writes_into_it(
        qapp, make_window, tmp_path):
    """File ▸ Open Layout on a copy kept aside at a reopen: it is shown and saved
    as a shared layout of the project (named after this bench); the copy itself
    is never autosaved into, also after edits."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    _put_working(p, _layout("Mine"), "Main", None)           # a 1.4.1 session
    w._switch_project(PID)
    [kept] = _kept_aside(p)
    with open(kept, "rb") as fh:
        before = fh.read()
    w._open_layout(kept)
    name = _bound(w)
    assert _shown(w) == ["Mine"] and name and name.startswith("Working_layout")
    assert hub.titles(name) == ["Mine"] and hub.titles("Main") == ["Theirs"]
    _rename_chart(w, "Mine, edited")
    _autosave(w)
    assert hub.titles(name) == ["Mine, edited"]
    with open(kept, "rb") as fh:
        assert fh.read() == before


# -- binding offline never collides with a colleague's layout ----------------------------
@pytest.mark.ui
def test_an_unbound_session_bound_offline_survives_a_colleagues_default(
        qapp, make_window, tmp_path):
    """Bench C starts with a 1.4.1 unbound session of a project whose cache has no
    layouts; meanwhile bench B published its own "Default". C binds its session
    before the hub connects — under C's own name, so B's record replaces nothing
    of C's: no 'replaced changes made here offline' notice, C keeps its dashboard
    across a reopen, and the hub ends up with both layouts."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {})
    w._project_mgr.set_active(PID)
    _quit(qapp, w, hub)
    _put_working(p, _layout("C's work"))                     # 1.4.1: unbound
    rec = dict(hub.record)
    rec["version"] = 2
    rec["layouts"] = {"Default": json.dumps({"version": 1, "devices": [], "dock": {},
                                             "layout": _layout("B's chart")})}
    hub.record = rec
    c = _start(qapp, make_window, tmp_path / "A", hub)
    c._shared_id = PID
    name = _bound(c)
    assert name and name.startswith("Working_layout") and _shown(c) == ["C's work"]
    notices = []
    c.hub.notice.connect(notices.append)
    hub.snapshot(c)
    _pump(qapp, timeout=1.0)
    hub.deliver()
    assert notices == [] and _shown(c) == ["C's work"]
    _reopen(c)
    assert _shown(c) == ["C's work"] and _bound(c) == name
    assert sorted(hub.record["layouts"]) == sorted(["Default", name])
    assert hub.titles("Default") == ["B's chart"]


# -- this bench's own change, replaced by a colleague's later publish ------------------
def _grep_kept(root, needle):
    """The files under ``root`` (outside any .git) that hold ``needle``."""
    hits = []
    for f in glob.glob(os.path.join(str(root), "**"), recursive=True):
        if os.path.isfile(f) and f"{os.sep}.git{os.sep}" not in f:
            with open(f, encoding="utf-8", errors="replace") as fh:
                if needle in fh.read():
                    hits.append(os.path.relpath(f, str(root)))
    return sorted(hits)


def _shared_rec(pid, layouts, version=1):
    return {"id": pid, "name": pid, "version": version, "deleted": False,
            "sources": [], "windows": [], "git_remote": "",
            "layouts": {n: json.dumps({"version": 1, "devices": [], "dock": {},
                                       "layout": lay}) for n, lay in layouts.items()}}


@pytest.mark.ui
@pytest.mark.parametrize("how", ["reopen", "restart"])
def test_a_change_made_here_that_a_stale_publish_replaced_is_kept_aside(
        qapp, make_window, tmp_path, how):
    """Both benches have the project open (a normal lab day). A renames a chart and
    it goes out; B, a 1.4.x, still shows its older copy and makes an unrelated edit, so
    B's autosave publishes its whole stale layout. The project has no repository on A, so
    the record replaces A's file. A's next reopen (or restart) shows the shared version —
    and keeps A's own rename aside first (A wrote it), named in the status bar; before,
    A's rename was gone from A's screen and files."""
    hub = _ProjectsHub()
    hub.record = _shared_rec(PID, {"Main": _layout("Pressure")})
    a = _start(qapp, make_window, tmp_path / "A", hub)
    hub._outbox.append(hub.record)
    hub.deliver()
    a._shared_id = PID
    a._switch_project(PID)
    _autosave(a)
    _rename_chart(a, "Pressure A")
    _autosave(a)
    hub.deliver()                                   # reaches B's disk, not B's screen
    stale = _layout("Pressure")                     # B: an unrelated edit
    stale["panels"].append({"id": "chart-2", "kind": "chart", "title": "Chart 2"})
    hub.record = _shared_rec(PID, {"Main": stale}, hub.record["version"] + 1)
    hub._outbox.append(hub.record)
    hub.deliver()
    assert hub.titles("Main") == ["Pressure", "Chart 2"]
    if how == "reopen":
        _reopen(a)
    else:
        a = _restart(qapp, make_window, a, tmp_path / "A", hub)
    assert _shown(a) == ["Pressure", "Chart 2"]     # the newer publish
    kept = _kept_aside(a._project_mgr.get(PID))
    assert len(kept) == 1 and "Pressure A" in open(kept[0], encoding="utf-8").read()
    assert f"hub_cache/{os.path.basename(kept[0])}" in a.statusBar().currentMessage()
    _autosave(a)
    assert _grep_kept(tmp_path / "A", "Pressure A") == [
        os.path.relpath(kept[0], str(tmp_path / "A"))]


@pytest.mark.ui
def test_a_bench_that_is_behind_publishes_only_its_own_change(qapp, make_window, tmp_path):
    """The same day with two benches of this version, also without a repository: B's
    unrelated edit leaves A's rename in the file, and nothing has to be kept aside."""
    hub = _ProjectsHub()
    hub.record = _shared_rec(PID, {"Main": _layout("Pressure")})
    a = _start(qapp, make_window, tmp_path / "A", hub)
    b = _start(qapp, make_window, tmp_path / "B", hub)
    hub._outbox.append(hub.record)
    hub.deliver()
    for w in (a, b):
        w._shared_id = PID
        w._switch_project(PID)
        _autosave(w)
    _rename_chart(a, "Pressure A")
    _autosave(a)
    hub.deliver()                                   # reaches B's disk, not B's screen
    b.dashboard.add_panel("chart")
    _autosave(b)
    hub.deliver()
    assert hub.titles("Main") == ["Pressure A", "Chart 2"]
    assert _shown(b) == ["Pressure", "Chart 2"], "nothing moves on B's screen"
    for w in (a, b):
        _reopen(w)
        assert _shown(w) == ["Pressure A", "Chart 2"]
    assert not _kept_aside(b._project_mgr.get(PID)), "the file is what B wrote there"


@pytest.mark.ui
def test_a_publish_that_failed_goes_out_with_the_next_autosave(
        qapp, make_window, tmp_path, monkeypatch):
    """A rename is written to the named layout, but its publish fails once
    (project.json locked while bump() saves it: an antivirus or sync tool on
    Windows). The next autosave publishes it — before, the baseline had moved
    past it and it never went out, so a colleague's next record rewrote the file
    and the reopen showed theirs with no copy of the rename kept."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Pressure")})
    w._switch_project(PID)
    _autosave(w)
    from ferrodac.core.projects import HubProject
    real = HubProject.bump
    once = []

    def locked(self):
        if not once:
            once.append(1)
            raise PermissionError(13, "locked", os.path.join(self.path, "project.json"))
        return real(self)
    monkeypatch.setattr(HubProject, "bump", locked)
    _rename_chart(w, "Pressure (calibrated)")
    _autosave(w)
    assert once and hub.titles("Main") == ["Pressure"]
    assert w.statusBar().currentMessage() == "Layout NOT autosaved — see the log"
    _autosave(w)                                    # nothing changed since: it still goes
    assert hub.titles("Main") == ["Pressure (calibrated)"]
    n = len(hub.published[w])
    _autosave(w)                                    # …once
    assert len(hub.published[w]) == n


# -- the first layout of a project cannot be saved -------------------------------------
@pytest.mark.ui
def test_the_app_starts_when_a_hub_projects_first_layout_cannot_be_saved(
        qapp, make_window, tmp_path, monkeypatch):
    """The app starts on a hub project with no layout and no working session here
    (shared under 1.4.1 without one) and the disk is full: the window comes up,
    the dashboard is left unbound (saved on this computer only) and the status
    bar says why — before, MainWindow() raised and the app did not start."""
    import errno
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {})
    w._project_mgr.set_active(PID)
    _quit(qapp, w, hub)
    if os.path.exists(p.working_path):
        os.remove(p.working_path)
    from ferrodac.ui.app import MainWindow
    real = MainWindow._write_session

    def full(self, path, *, working=False):
        if not working:
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(self, path, working=working)
    monkeypatch.setattr(MainWindow, "_write_session", full)
    w2 = make_window(app_dir=tmp_path / "A")
    assert w2._project_mgr.active.id == PID and w2._active_layout_path is None
    assert "could not be saved" in w2.statusBar().currentMessage()
    monkeypatch.setattr(MainWindow, "_write_session", real)
    assert _pump(qapp, lambda: w2._autosave_on, timeout=5.0)
    _autosave(w2)
    assert p.layouts() == [] and os.path.exists(p.working_path)


@pytest.mark.ui
def test_a_first_layout_that_cannot_be_saved_never_writes_into_the_previous_project(
        qapp, make_window, tmp_path, monkeypatch):
    """Switching from bound hub project h1 to hub project h2 (no layout, no
    working session here); writing h2's new "Default" fails once. The switch
    completes, h2 is left unbound, and h1's layout is never written with h2's
    dashboard — before, the switch raised, the autosave target stayed on h1's
    file, and the next reopen of h1 took that clobber for a colleague's version."""
    import errno
    hub = _ProjectsHub()
    w = _start(qapp, make_window, tmp_path / "A", hub)
    for rec in (_shared_rec("h1", {"Main": _layout("Mine")}), _shared_rec("h2", {})):
        hub._outbox.append(rec)
    hub.deliver()
    w._switch_project("h1")
    _rename_chart(w, "Mine, renamed")
    _autosave(w)
    p1 = w._project_mgr.get("h1")
    from ferrodac.ui.app import MainWindow
    real = MainWindow._write_session
    once = []

    def flaky(self, path, *, working=False):
        if not working and f"{os.sep}h2{os.sep}" in path and not once:
            once.append(path)
            raise OSError(errno.ENOSPC, "No space left on device", path)
        return real(self, path, working=working)
    monkeypatch.setattr(MainWindow, "_write_session", flaky)
    w._switch_project("h2")
    assert once and w._project_mgr.active.id == "h2" and w._active_layout_path is None
    assert "could not be saved" in w.statusBar().currentMessage()
    _autosave(w)
    assert _on_disk(p1, "Main") == ["Mine, renamed"]
    w._switch_project("h1")
    assert _shown(w) == ["Mine, renamed"] and _bound(w) == "Main"
    assert "changed on another bench" not in w.statusBar().currentMessage()


# -- the next layout does not import after the open one is deleted -----------------------
_NEWER = {"panels": {"chart-9": {"kind": "chart", "title": "Colleague's 1.5 layout"}}}


@pytest.mark.ui
@pytest.mark.parametrize("how", ["here", "colleague"])
def test_a_layout_that_does_not_import_is_never_bound_in_place_of_a_deleted_one(
        qapp, make_window, tmp_path, monkeypatch, how):
    """The open layout is deleted (here, or by a colleague) and the next one does
    not import (a newer format): the one after it is shown; when none imports,
    this bench's dashboard stays on screen unbound and the status bar says so.
    No layout is written with a dashboard it did not load — before, the deleted
    layout's dashboard was bound to "Other" and the first edit published it
    over the colleague's layout, with the status bar naming "Other"."""
    layouts = {"Main": _layout("Mine"), "Other": _NEWER}
    if how == "here":
        layouts["Zeta"] = _layout("Z")
    w, hub, p = _hub_project(qapp, make_window, tmp_path, layouts)
    w._switch_project(PID)
    _autosave(w)
    if how == "here":
        monkeypatch.setattr(w, "_confirm", lambda *a, **k: True)
        w._navigator_edit("delete_layout", {"path": p.layout_path("Main")})
        assert _bound(w) == "Zeta" and _shown(w) == ["Z"]       # Other is skipped
        assert "showing “Zeta”" in w.statusBar().currentMessage()
        w._navigator_edit("delete_layout", {"path": p.layout_path("Zeta")})
    else:
        blobs = {}
        for n in p.layouts():
            with open(p.layout_path(n), encoding="utf-8") as fh:
                blobs[n] = fh.read()
        _colleague_record(hub, p, blobs)
        _colleague_record(hub, p, {"Other": blobs["Other"]})   # a colleague deletes Main
        _reopen(w)
        assert len(_kept_aside(p)) == 1
    assert _bound(w) is None and _shown(w) == (["Z"] if how == "here" else ["Mine"])
    msg = w.statusBar().currentMessage()
    assert "no other layout of it could be shown" in msg and "“Other”" not in msg
    _rename_chart(w, "Mine, edited")
    _autosave(w)
    with open(p.layout_path("Other"), encoding="utf-8") as fh:
        assert json.load(fh)["layout"] == _NEWER
    assert json.loads(hub.record["layouts"]["Other"])["layout"] == _NEWER


# -- a working session that cannot be read -------------------------------------------
@pytest.mark.ui
@pytest.mark.parametrize("case", ["locked", "truncated"])
def test_an_unreadable_working_session_never_publishes_another_projects_dashboard(
        qapp, make_window, tmp_path, monkeypatch, case):
    """A hub project's working.json cannot be read when it is opened — a sharing
    violation (an antivirus, backup or sync tool on Windows) or a truncated file.
    The project's shared layout is shown, never the previous project's dashboard;
    the unreadable file is kept aside, or (when even that copy fails) left
    untouched until the next open, which restores it. Before, the previous
    (local) project's dashboard stayed on screen, was autosaved into this
    project's working.json, and the next open published it into the project."""
    import builtins
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": _layout("Theirs")})
    base_l = _layout("Theirs")
    _put_working(p, _layout("Mine"), "Main", _note("Main", base_l, base_l))
    w._switch_project(PID)                          # "changed here": Mine goes out
    _autosave(w)
    assert hub.titles("Main") == ["Mine"]
    home = _home(w)
    w._switch_project(home)
    _rename_chart(w, "Private home chart")
    _autosave(w)
    real_open = builtins.open
    if case == "truncated":
        with open(p.working_path, "w", encoding="utf-8") as fh:
            fh.write('{"version": 1, "layout": {"panels": [')
    with open(p.working_path, "rb") as fh:
        before = fh.read()
    if case == "locked":
        fails = {"n": 0}

        def locked(file, mode="r", *a, **k):
            if (os.path.abspath(str(file)) == os.path.abspath(p.working_path)
                    and "r" in mode and fails["n"] < 2):
                fails["n"] += 1
                raise PermissionError(13, "The process cannot access the file because "
                                          "it is being used by another process", str(file))
            return real_open(file, mode, *a, **k)
        monkeypatch.setattr(builtins, "open", locked)
    w._switch_project(PID)
    monkeypatch.setattr(builtins, "open", real_open)
    assert _shown(w) == ["Mine"] and _bound(w) == "Main"     # the shared layout
    assert "could not be read" in w.statusBar().currentMessage()
    _autosave(w)
    kept = _kept_aside(p)
    if case == "locked":
        assert kept == []
        with open(p.working_path, "rb") as fh:
            assert fh.read() == before                       # left untouched
    else:
        assert len(kept) == 1
        with open(kept[0], "rb") as fh:
            assert fh.read() == before
    n = len(hub.published[w])
    _reopen(w)
    _autosave(w)
    assert _shown(w) == ["Mine"] and _bound(w) == "Main"
    assert len(hub.published[w]) == n and sorted(hub.record["layouts"]) == ["Main"]
    assert "Private home chart" not in json.dumps(hub.record)


# -- the catch-up after the hub's first delivery ----------------------------------------
def _closed_while_a_renames(qapp, make_window, tmp_path, hub):
    """B quits; A renames the chart; B starts again (restored from the cache, the
    hub not connected yet): the catch-up is armed."""
    a, b = _share_and_open_on_b(qapp, make_window, tmp_path, hub, "Pressure")
    _quit(qapp, b, hub)
    _rename_chart(a, "Pressure NEW")
    _autosave(a)
    hub.deliver()
    b = _start(qapp, make_window, tmp_path / "B", hub)
    b._shared_id = a._shared_id
    assert _shown(b) == ["Pressure"]
    return a, b


@pytest.mark.ui
def test_the_catch_up_does_not_request_the_devices_again(qapp, make_window, tmp_path):
    """The catch-up re-imports the layout inside this bench's session as it is:
    the devices are not requested again (their saved options and rates would be
    sent to every running instrument once more)."""
    hub = _ProjectsHub()
    a, b = _closed_while_a_renames(qapp, make_window, tmp_path, hub)
    calls = []
    real_req = b.manager.request_devices
    b.manager.request_devices = lambda entries: (calls.append(list(entries)),
                                                 real_req(entries))[1]
    hub.snapshot(b)
    _pump(qapp)
    assert _shown(b) == ["Pressure NEW"] and calls == []


@pytest.mark.ui
def test_a_delivery_long_after_the_open_does_not_reopen_the_project(
        qapp, make_window, tmp_path, monkeypatch):
    """The hub was down when B started; its first record comes hours later. The
    dashboard is not rebuilt under the running bench: the colleague's version
    shows at the next reopen."""
    from ferrodac.ui import app as app_mod
    monkeypatch.setattr(app_mod, "CATCH_UP_WINDOW_S", 0.0, raising=False)
    hub = _ProjectsHub()
    a, b = _closed_while_a_renames(qapp, make_window, tmp_path, hub)
    panels = [id(x) for x in b.dashboard.panels()]
    hub.snapshot(b)
    _pump(qapp)
    assert _shown(b) == ["Pressure"] and [id(x) for x in b.dashboard.panels()] == panels
    _reopen(b)
    assert _shown(b) == ["Pressure NEW"]


@pytest.mark.ui
def test_the_catch_up_waits_for_an_open_panel_dialog(qapp, make_window, tmp_path):
    """The hub's first record arrives while the user has a chart's ⚙ dialog open
    and types a new name: the catch-up waits for the dialog, the name typed is
    applied and kept (the colleague's version is left to the next reopen) —
    before, the panels were rebuilt under the dialog and the name was lost."""
    from qtpy.QtCore import QTimer
    from qtpy.QtWidgets import QApplication
    hub = _ProjectsHub()
    a, b = _closed_while_a_renames(qapp, make_window, tmp_path, hub)
    seen = {}

    def in_dialog():
        dlg = QApplication.activeModalWidget()
        seen["dialog"] = dlg is not None
        hub.snapshot(b)                            # the record arrives meanwhile
        _pump(qapp)
        seen["during"] = _shown(b)
        dlg._w["name"][1].setText("B typed this")
        dlg.accept()
    QTimer.singleShot(0, in_dialog)
    panel = next(x for x in b.dashboard.panels() if x.kind == "chart")
    b.dashboard._configure_panel(panel)            # exec(): the dialog's modal loop
    _pump(qapp, timeout=0.6)                       # the catch-up's re-check runs
    assert seen == {"dialog": True, "during": ["Pressure"]}
    assert _shown(b) == ["B typed this"]
    _autosave(b)
    assert hub.titles() == ["B typed this"]


# -- a shared layout shown in place of this bench's could not be ------------------------
@pytest.mark.ui
@pytest.mark.parametrize("case", ["not-kept-aside", "does-not-import"])
def test_a_change_to_the_session_kept_on_screen_is_never_published_over_the_shared_one(
        qapp, make_window, tmp_path, monkeypatch, case):
    """The shared version should replace this bench's session, but the session
    could not be kept aside, or the shared layout does not import: the session
    stays on screen and "is not shared". A change made to it after that stays in
    this machine's working session — it is not written over the colleague's
    layout or published — and the next reopen keeps it aside before it shows
    the shared version. Before, the first change replaced the colleague's layout
    for everyone."""
    import builtins
    if case == "not-kept-aside":
        shared = _layout("Theirs")
        w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": shared})
        _put_working(p, _layout("Mine"), "Main", None)            # a 1.4.1 session
        real_open = builtins.open

        def no_copies(file, mode="r", *a, **k):
            if "x" in mode and ".working-" in os.path.basename(str(file)):
                raise PermissionError(13, "Permission denied", str(file))
            return real_open(file, mode, *a, **k)
        monkeypatch.setattr(builtins, "open", no_copies)
        w._switch_project(PID)
        monkeypatch.setattr(builtins, "open", real_open)
        assert "is not shared" in w.statusBar().currentMessage()
    else:
        shared = {"panels": {"chart-1": {"kind": "chart", "title": "Theirs v2"}}}
        w, hub, p = _hub_project(qapp, make_window, tmp_path, {"Main": shared})
        _rename_chart(w, "Mine")
        _put_working(p, w.dashboard.export_layout(), "Main", None)
        w._switch_project(PID)
        assert "could not be shown" in w.statusBar().currentMessage()
    assert _shown(w) == ["Mine"]
    _rename_chart(w, "Mine 2")
    _autosave(w)
    with open(p.layout_path("Main"), encoding="utf-8") as fh:
        assert json.load(fh)["layout"] == shared
    assert hub.published[w] == []
    with open(p.working_path, encoding="utf-8") as fh:
        assert _titles(json.load(fh)["layout"]) == ["Mine 2"]
    _reopen(w)
    kept = [k for k in _kept_aside(p) if "Mine 2" in open(k, encoding="utf-8").read()]
    assert len(kept) == 1
