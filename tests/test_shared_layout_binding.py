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
#: exactly these; the per-machine keys stay in working.json
SHARED_KEYS = {"version", "devices", "layout", "dock"}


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

    # an edit after a restart still goes out; one that arrives while B is closed
    # is shown when B starts again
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
def test_an_unbound_session_of_a_project_without_layouts_becomes_its_default(
        qapp, make_window, tmp_path):
    """1.4.1 shared a project without a named layout: the hub copy has only this
    machine's working.json. Opening it makes that the shared "Default", at once."""
    w, hub, p = _hub_project(qapp, make_window, tmp_path, {})
    _put_working(p, _layout("Mine"))
    w._switch_project(PID)
    assert _shown(w) == ["Mine"] and _bound(w) == "Default"
    assert hub.titles() == ["Mine"]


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
def _note(stem, shared, here):
    return base_note(stem, canonical_layout(shared), canonical_layout(here))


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
