"""Forward-compat guards (release 1.4.1, DESIGN §23.8): what a NEWER ferroDAC puts on
today's shared channels stays out of this version's hands.

* The Lab — the reserved hub project id ``ferrodac-lab`` — is listed as "Lab (needs
  a newer ferroDAC)" and can never be opened, switched to, renamed, curated,
  published or synced: not from the navigator, the offline cache list, the startup
  restore, the pending landing after a connect, nor the local API. Its record and
  cache folder are kept exactly as today.
* Campaign events — SYSTEM tags of kind ``campaign-event`` — are read-only (no
  edit, drag, relabel, re-file or delete from any UI path, API verb, procedure or
  device tag sink) and never shown (Events, chart tag lines, tag search/filters,
  tag.list, tags.csv), yet kept in the catalog exactly as received; a peer's
  tombstone of one is never re-sent at connect. A user's own tag of that free-text
  kind stays ordinary; no new tag takes the kind.

The behavioural tests use the literal id and kind (not core.reserved), so each one
fails on a build without the guards for the behaviour itself.
"""

import json
import os
import types

import pytest

pytest.importorskip("qtpy")

LAB = "ferrodac-lab"
LAB_NAME = "Lab: instruments, campaigns, systems (needs a newer ferroDAC)"
EV = "campaign-event"
T = 1.7e9


# -- helpers ---------------------------------------------------------------------
def _rec(pid, name, version=1, **kw):
    return {"id": pid, "name": name, "version": version, "deleted": False,
            "sources": [], "windows": [], "layouts": {}, **kw}


def _lab_rec(version=1):
    return _rec(LAB, LAB_NAME, version,
                git_remote="https://git.example/ferrodac/ferrodac-lab.git")


def _event(eid="e0" * 32, t=T + 5, label="campaign open", version=1):
    """A campaign event as a newer ferroDAC writes it: a create-once SYSTEM tag,
    filed under the Lab, its payload the canonical event JSON."""
    from ferrodac.core.tag import Marker
    return Marker(eid, float(t), kind=EV, label=label, origin_kind="system",
                  origin_id="ferrodac@bench-b",
                  payload={"event": '{"campaign":"20261215-k3f9x2","op":"open"}'},
                  projects=[LAB], refs=["campaign:20261215-k3f9x2"], version=version)


def _lab_clone(path):
    """A folder holding a clone of the Lab (its compat-stub project.json)."""
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "project.json"), "w", encoding="utf-8") as fh:
        json.dump({"ferrodac_project": 1, "id": LAB, "name": LAB_NAME,
                   "version": 3}, fh)
    return str(path)


def _snapshot_dir(path):
    """{relpath: bytes} of every file under ``path``."""
    out = {}
    for root, _dirs, files in os.walk(path):
        for f in files:
            full = os.path.join(root, f)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, path)] = fh.read()
    return out


def _mgr(tmp_path):
    from ferrodac.core.projects import ProjectManager
    m = ProjectManager(str(tmp_path / "projects.json"),
                       hub_cache_dir=str(tmp_path / "hub_cache"))
    m.ensure_default(default_dir=str(tmp_path / "projects" / "Default"))
    return m


def _row(w, pid):
    from qtpy.QtCore import Qt
    root = w.navigator._tree.invisibleRootItem()
    for i in range(root.childCount()):
        it = root.child(i)
        if (it.data(0, Qt.ItemDataRole.UserRole) or {}).get("id") == pid:
            return it
    return None


def _pump(qapp, cond=lambda: False, timeout=0.3):
    import time
    end = time.time() + timeout
    while time.time() < end and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


# -- the predicates (core.reserved) ----------------------------------------------
def test_reserved_names_are_their_own_predicates_and_is_safe_id_is_unchanged():
    from ferrodac.core.reserved import (is_reserved_project_id, is_reserved_tag,
                                        is_reserved_tag_kind)
    from ferrodac.core.tag import Marker
    from ferrodac.core.wirecheck import is_safe_id
    assert is_reserved_project_id(LAB) and is_reserved_project_id("Ferrodac-LAB")
    assert not is_reserved_project_id("ferrodac-lab-2")
    assert not is_reserved_project_id(None) and not is_reserved_project_id("")
    assert is_safe_id(LAB)                         # the hub's rule stays as it is
    assert is_reserved_tag_kind(EV) and not is_reserved_tag_kind("campaign")
    assert is_reserved_tag({"kind": EV, "origin_kind": "system"})
    assert is_reserved_tag(_event())
    assert not is_reserved_tag(Marker("x", T, kind="tag"))


def test_a_campaign_event_is_the_kind_written_as_a_system_tag_not_the_kind_alone():
    """Tag kinds are free text: a user may have typed "campaign-event" before 1.4.1.
    Only the SYSTEM tag a newer ferroDAC writes is a campaign event."""
    from ferrodac.core.reserved import is_reserved_tag
    from ferrodac.core.tag import ORIGIN_SYSTEM, Marker
    for origin in ("user", "device", "procedure", "processor"):
        assert not is_reserved_tag(Marker("u", T, kind=EV, origin_kind=origin))
        assert not is_reserved_tag({"kind": EV, "origin_kind": origin})
    assert not is_reserved_tag({"kind": EV})          # a dict without an origin: a user's
    assert is_reserved_tag(Marker("s", T, kind=EV, origin_kind=ORIGIN_SYSTEM))
    from ferrodac.core.reserved import RESERVED_TAG_ORIGIN
    assert RESERVED_TAG_ORIGIN == ORIGIN_SYSTEM       # the stdlib-only spelling holds


# -- (a) the Lab: the project manager ---------------------------------------------
def test_a_lab_record_is_stored_as_today_but_never_listed_resolved_or_activated(
        tmp_path):
    mgr = _mgr(tmp_path)
    before = mgr.active.id
    p = mgr.apply_hub_record(_lab_rec(version=4))
    assert p is not None and p.id == LAB              # applied (stored) as today …
    folder = tmp_path / "hub_cache" / LAB
    with open(folder / "project.json", encoding="utf-8") as fh:
        meta = json.load(fh)
    assert meta["name"] == LAB_NAME and meta["version"] == 4
    assert mgr.hub_copy(LAB) is p and mgr.is_on_hub(LAB)
    # … but never listed, resolved or activated
    assert LAB not in [x.id for x in mgr.projects()]
    assert [x.id for x in mgr.reserved_projects()] == [LAB]
    assert mgr.get(LAB) is None
    assert mgr.set_active(LAB) is False and mgr.active.id == before
    before_files = _snapshot_dir(str(folder))
    assert mgr.bump_hub(p) == {}                      # never bumped nor published
    assert _snapshot_dir(str(folder)) == before_files


def test_the_offline_cache_list_keeps_the_lab_folder_untouched_and_unlisted(tmp_path):
    """#53 lists cached hub projects at startup: the Lab's cache is adopted (kept,
    shown as the Lab row) but never listed as a project, and nothing in it is
    written."""
    mgr = _mgr(tmp_path)
    mgr.apply_hub_record(_lab_rec(version=2))
    mgr.apply_hub_record(_rec("hubX", "Shared X", 3))
    folder = str(tmp_path / "hub_cache" / LAB)
    before = _snapshot_dir(folder)
    again = _mgr(tmp_path)                            # a restart, no hub
    assert sorted(x.id for x in again.projects()) == sorted(
        [again.active.id, "hubX"]) and LAB not in [x.id for x in again.projects()]
    assert [x.id for x in again.reserved_projects()] == [LAB]
    assert again.get(LAB) is None
    assert _snapshot_dir(folder) == before


def test_the_startup_restore_never_lands_on_the_lab(tmp_path):
    """A 1.4.0 bench could open the Lab; 1.4.1 starting with it as the remembered
    active project lands on a project of its own instead."""
    mgr = _mgr(tmp_path)
    mgr.apply_hub_record(_lab_rec())
    reg = tmp_path / "projects.json"
    data = json.loads(reg.read_text(encoding="utf-8"))
    data["active"] = LAB
    reg.write_text(json.dumps(data), encoding="utf-8")
    again = _mgr(tmp_path)
    assert again.active is not None and again.active.id != LAB
    assert again.pending_active == ""


def test_a_remembered_lab_is_never_awaited_for_the_landing_after_connect(tmp_path):
    """The Lab not cached yet: it is not kept as the pending active project (the app
    would land on it once the hub delivers it)."""
    _mgr(tmp_path)                                    # the registry and a Default
    reg = tmp_path / "projects.json"
    data = json.loads(reg.read_text(encoding="utf-8"))
    data["active"] = LAB
    reg.write_text(json.dumps(data), encoding="utf-8")
    again = _mgr(tmp_path)
    assert again.pending_active == ""
    again.apply_hub_record(_lab_rec())
    assert again.active.id != LAB


def test_a_lab_clone_is_never_adopted_shared_or_left_as_the_only_project(tmp_path):
    from ferrodac.core.projects import ProjectManager
    clone = _lab_clone(tmp_path / "clones" / "lab")
    mgr = _mgr(tmp_path)
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mgr.track(clone)                              # ＋ Project ▸ Local folder…
    assert mgr.get(LAB) is None and LAB not in [x.id for x in mgr.projects()]
    # a 1.4.0 registry that tracked a clone of the Lab (⬇ Clone…) and nothing else:
    # the clone stays registered (its path is not dropped) but a Default is made
    reg = tmp_path / "solo" / "projects.json"
    os.makedirs(reg.parent)
    reg.write_text(json.dumps({"projects": [clone], "active": LAB}), encoding="utf-8")
    solo = ProjectManager(str(reg), hub_cache_dir=str(tmp_path / "solo" / "hub_cache"))
    p = solo.ensure_default(default_dir=str(tmp_path / "solo" / "Default"))
    assert p is not None and p.id != LAB and p.name == "Default"
    assert [x.id for x in solo.reserved_projects()] == [LAB]
    assert solo.share_to_hub(LAB) == {}               # never published from here
    assert clone in json.loads(reg.read_text(encoding="utf-8"))["projects"]


def test_a_lab_clone_at_the_default_path_gets_the_default_beside_it(tmp_path):
    from ferrodac.core.projects import ProjectManager
    default = tmp_path / "projects" / "Default"
    _lab_clone(default)
    before = _snapshot_dir(str(default))
    mgr = ProjectManager(str(tmp_path / "projects.json"),
                         hub_cache_dir=str(tmp_path / "hub_cache"))
    p = mgr.ensure_default(default_dir=str(default))
    assert p is not None and p.id != LAB
    assert os.path.normcase(p.path) != os.path.normcase(str(default))
    assert _snapshot_dir(str(default)) == before


def test_a_cached_lab_and_a_lab_clone_at_the_default_path_still_give_a_default(
        tmp_path):
    """A 1.4.0 bench cloned the Lab to the default path and has the Lab in its hub
    cache, and nothing else: the clone is no share leftover (the Lab is never
    listed), so a Default is made beside it — startup never ends with no project."""
    from ferrodac.core.projects import ProjectManager
    default = tmp_path / "projects" / "Default"
    _lab_clone(default)
    reg, cache = str(tmp_path / "projects.json"), str(tmp_path / "hub_cache")
    ProjectManager(reg, hub_cache_dir=cache).apply_hub_record(_lab_rec())
    before = _snapshot_dir(str(default))
    mgr = ProjectManager(reg, hub_cache_dir=cache)    # the restart
    p = mgr.ensure_default(default_dir=str(default))
    assert p is not None and p.id != LAB and p.name == "Default"
    assert os.path.normcase(p.path) != os.path.normcase(str(default))
    assert [x.id for x in mgr.projects()] == [p.id]
    assert [x.id for x in mgr.reserved_projects()] == [LAB]
    assert _snapshot_dir(str(default)) == before


def test_a_remembered_lab_is_reported_once_and_the_registry_is_left_as_it_is(
        tmp_path):
    from ferrodac.core.projects import ProjectManager
    mgr = _mgr(tmp_path)
    assert mgr.take_lab_was_active() is False         # an ordinary start: nothing to say
    mgr.apply_hub_record(_lab_rec())
    reg = tmp_path / "projects.json"
    data = json.loads(reg.read_text(encoding="utf-8"))
    data["active"] = LAB
    reg.write_text(json.dumps(data), encoding="utf-8")
    raw = reg.read_bytes()
    again = ProjectManager(str(reg), hub_cache_dir=str(tmp_path / "hub_cache"))
    again.ensure_default(default_dir=str(tmp_path / "projects" / "Default"))
    assert again.active.id != LAB
    assert again.take_lab_was_active() is True
    assert again.take_lab_was_active() is False       # said once per start
    assert reg.read_bytes() == raw                    # a rollback to 1.4.0 finds it as it was


# -- (a) the Lab: the app ----------------------------------------------------------
@pytest.mark.ui
def test_the_navigator_shows_the_lab_greyed_and_a_click_never_opens_it(
        qapp, make_window):
    from qtpy.QtCore import Qt
    w = make_window()
    mgr = w._project_mgr
    before = mgr.active.id
    w.hub._on_project_gui(_lab_rec())
    it = _row(w, LAB)
    assert it is not None and "Lab (needs a newer ferroDAC)" in it.text(0)
    assert LAB_NAME not in it.text(0)                 # never the record's name
    assert not (it.flags() & Qt.ItemFlag.ItemIsSelectable)
    assert w.navigator._actions_for(it.data(0, Qt.ItemDataRole.UserRole)) == []
    assert w.navigator._actions_for({"t": "project", "id": LAB}) == []
    w.navigator._on_clicked(it)
    _pump(qapp)
    assert mgr.active.id == before
    w._switch_project(LAB)                            # any other caller
    assert mgr.active.id == before
    assert "newer ferroDAC" in w.statusBar().currentMessage()
    assert os.path.isfile(os.path.join(mgr.hub_copy(LAB).path, "project.json"))


@pytest.mark.ui
def test_the_store_prune_still_protects_the_lab_copys_recordings(qapp, make_window):
    """Not listed is not forgotten: a recording a 1.4.0 bench filed in the Lab's
    cache folder keeps its data protected from a prune."""
    w = make_window()
    w.hub._on_project_gui(_lab_rec())
    run = os.path.join(w._project_mgr.hub_copy(LAB).path, "reports", "run1")
    os.makedirs(run)
    with open(os.path.join(run, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({"t0": T, "t1": T + 60}, fh)
    assert (T, T + 60) in w._protected_spans()


@pytest.mark.ui
def test_the_app_never_lands_on_a_remembered_lab_when_the_hub_delivers_it(
        qapp, make_window, tmp_path):
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.close()
    reg = app_dir / "projects.json"
    data = json.loads(reg.read_text(encoding="utf-8"))
    data["active"] = LAB
    reg.write_text(json.dumps(data), encoding="utf-8")
    w2 = make_window(app_dir=app_dir)
    mgr = w2._project_mgr
    before = mgr.active.id
    w2.hub._on_project_gui(_lab_rec())                # the connect delivers it
    _pump(qapp)
    assert mgr.active.id == before != LAB


@pytest.mark.ui
def test_a_lab_record_is_never_published_nor_its_copy_synced(qapp, make_window):
    w = make_window()
    sent = []
    w.hub._projsync = types.SimpleNamespace(      # a project channel (closeEvent's
        publish=sent.append,                       # hub.disconnect stops it too)
        unanswered=lambda: False,
        request_stop=lambda: None, join_worker=lambda timeout=None: True)
    w.hub._on_project_gui(_lab_rec(version=5))
    # the hub lists it at an OLDER version: a 1.4.0 bench answers with its copy
    w.hub._on_project_gui(_lab_rec(version=3))
    w.hub.publish_project(_lab_rec(version=9))        # any other publish path
    w.hub.publish_project({**_lab_rec(version=10), "deleted": True})
    assert sent == []
    w.hub.publish_project(_rec("other", "Other", 2))
    assert [r["id"] for r in sent] == ["other"]
    elig = w._project_sync.eligible(LAB)
    assert not elig and "newer ferroDAC" in elig.reason


@pytest.mark.ui
def test_adding_a_lab_clone_as_a_local_project_is_refused_and_said(
        qapp, make_window, tmp_path, monkeypatch):
    from ferrodac.ui import app as app_mod
    w = make_window()
    clone = _lab_clone(tmp_path / "lab-clone")
    said = []
    monkeypatch.setattr(app_mod.QFileDialog, "getExistingDirectory",
                        staticmethod(lambda *a, **k: clone))
    monkeypatch.setattr(app_mod.QMessageBox, "warning",
                        staticmethod(lambda _p, title, text, *a, **k: said.append(text)))
    before = w._project_mgr.active.id
    w._add_project()
    assert said and "newer ferroDAC" in said[0]
    assert w._project_mgr.active.id == before
    assert LAB not in [p.id for p in w._project_mgr.projects()]


@pytest.mark.ui
def test_the_local_api_refuses_every_project_verb_on_the_lab(control_surface, tmp_path):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    w.hub._on_project_gui(_lab_rec())
    mgr = w._project_mgr
    before = mgr.active.id
    lab_meta = os.path.join(mgr.hub_copy(LAB).path, "project.json")
    with open(lab_meta, "rb") as fh:
        meta_before = fh.read()
    listed = s.dispatch("project.list", scope="read")
    assert LAB not in [p["id"] for p in listed["projects"]]
    for verb, payload in (("project.switch", {"id": LAB}),
                          ("project.info", {"id": LAB}),
                          ("project.rename", {"id": LAB, "name": "Mine now"}),
                          ("project.set_description", {"id": LAB, "description": "x"}),
                          ("project.set_span", {"id": LAB, "t0": T}),
                          ("project.backup", {"id": LAB,
                                              "dest": str(tmp_path / "lab.zip")}),
                          ("project.create", {"path": _lab_clone(tmp_path / "c")}),
                          ("tag.add", {"label": "x", "refs": [f"project:{LAB}"]})):
        with pytest.raises(ControlError, match="newer ferroDAC"):
            s.dispatch(verb, payload, scope="admin", confirm=True)
    assert mgr.active.id == before
    with open(lab_meta, "rb") as fh:
        assert fh.read() == meta_before               # renamed / described: never
    assert not os.path.exists(tmp_path / "lab.zip")


# -- (b) campaign events: the tag model -------------------------------------------
@pytest.mark.ui
def test_a_campaign_event_is_kept_as_received_and_never_shown(qapp):
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import marker_to_dict
    mm = MarkerModel()
    ev = _event()
    want = marker_to_dict(_event())
    plain = mm.add(T, "plain")
    assert mm.upsert(ev) is True                       # a peer's: stored as received
    assert mm.raw(ev.id) is ev and ev in mm.snapshot()
    assert [d for d in mm.to_list() if d["id"] == ev.id] == [want]
    # … and left out of every query the views, the search and the exports use
    assert [m.id for m in mm.all()] == [plain]
    assert [m.id for m in mm.visible(include_hidden=True)] == [plain]
    assert mm.get(ev.id) is None and mm.of_kind(EV) == []
    assert EV not in mm.group_counts("kind")
    assert [d["id"] for d in mm.to_list(include_unparsed=False,
                                        include_reserved=False)] == [plain]
    mm.set_device_lens(frozenset())
    assert mm.outside_device_lens() == 0
    # the catalog file round-trips it unchanged (tags.json)
    again = MarkerModel()
    again.from_list(json.loads(json.dumps(mm.to_list())))
    assert marker_to_dict(again.raw(ev.id)) == want
    # a peer's newer version (a 1.4.0 relabel, a tombstone) is stored as received too
    newer = _event(label="relabelled by 1.4.0", version=2)
    assert mm.upsert(newer) is True and mm.raw(ev.id).label == "relabelled by 1.4.0"


@pytest.mark.ui
def test_no_local_change_ever_reaches_a_campaign_event(qapp):
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import Marker, marker_to_dict
    mm = MarkerModel()
    ev = _event()
    mm.upsert(ev)
    want = marker_to_dict(_event())
    changed, removed = [], []
    mm.tag_changed.connect(changed.append)
    mm.tag_removed.connect(removed.append)
    for act in (lambda: mm.update(ev.id, label="mine"),
                lambda: mm.move(ev.id, T + 99),
                lambda: mm.remove(ev.id),
                lambda: mm.add_to_project(ev.id, "p1"),
                lambda: mm.remove_from_project(ev.id, LAB),
                lambda: mm.add(T, "new", kind=EV),
                lambda: mm.add(T, "same id", mid=ev.id)):
        with pytest.raises(ValueError, match="newer ferroDAC"):
            act()
    assert marker_to_dict(mm.raw(ev.id)) == want and changed == [] and removed == []
    # a device / procedure on this box never writes the kind nor overwrites one
    assert mm.upsert_local(Marker("dev1", T, kind=EV, origin_kind="device")) is False
    assert mm.upsert_local(Marker(ev.id, T, kind="alarm", version=5)) is False
    assert mm.raw("dev1") is None and marker_to_dict(mm.raw(ev.id)) == want
    # an ordinary tag never becomes one (it would leave every view here)
    mid = mm.add(T, "plain")
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mm.update(mid, kind=EV)
    assert mm.get(mid).kind == "tag"
    # … and nothing is filed under the Lab from here
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mm.add_to_project(mid, LAB)
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mm.add(T, "lab", refs=[f"project:{LAB}"])
    assert changed == [mid]


# -- (b) campaign events: the app's views, verbs, procedures and sinks --------------
@pytest.mark.ui
def test_the_events_dock_and_the_charts_never_show_a_campaign_event(qapp):
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.ui.docks import EventsPanel
    from ferrodac.ui.panels import ChartPanel
    mm = MarkerModel()
    plain = mm.add(T, "plain campaign note")
    ev = _event()
    mm.upsert(ev)
    panel = EventsPanel(mm, types.SimpleNamespace(rel=lambda t: t))
    p = ChartPanel()
    try:
        panel.show()
        assert _pump(qapp, lambda: plain in panel._cards, timeout=3.0)
        assert ev.id not in panel._cards
        assert "(1)" in panel._label.text()           # the count leaves it out too
        assert EV not in panel._kinds()
        panel._search.setText("campaign")             # the search never finds it
        _pump(qapp)
        assert plain in panel._cards and ev.id not in panel._cards
        p.resize(800, 300)
        p.show()
        p.plot.setXRange(T - 50, T + 50, padding=0)
        p.attach_session(SessionClock(), mm)
        _pump(qapp, lambda: plain in p._marker_lines, timeout=2.0)
        assert plain in p._marker_lines and ev.id not in p._marker_lines
    finally:
        p.close()
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


@pytest.mark.ui
def test_the_tag_dialog_never_offers_or_accepts_the_campaign_event_type(qapp):
    from qtpy.QtWidgets import QDialog
    from ferrodac.ui.docks import _MarkerDialog
    dlg = _MarkerDialog("x", kinds=[EV, "note"], proc_kinds=[(EV, "Campaign hook")])
    try:
        items = [dlg._kind.itemText(i) for i in range(dlg._kind.count())]
        assert not any(EV in t for t in items) and "note" in items
        dlg._kind.setCurrentText(EV)                  # typed by hand
        dlg.accept()
        assert dlg.result() != QDialog.DialogCode.Accepted
        assert "newer ferroDAC" in dlg.refusal()
        dlg._kind.setCurrentText("note")
        dlg.accept()
        assert dlg.result() == QDialog.DialogCode.Accepted
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_the_tag_verbs_never_list_edit_or_delete_a_campaign_event(control_surface):
    from ferrodac.core.control import ControlError
    from ferrodac.core.tag import marker_to_dict
    w, s = control_surface
    mm = w.dashboard.markers
    plain = mm.add(T, "plain")
    ev = _event()
    mm.upsert(ev)
    want = marker_to_dict(_event())
    ids = [d["id"] for d in s.dispatch("tag.list", scope="read")]
    assert plain in ids and ev.id not in ids
    assert s.dispatch("tag.list", {"kind": EV}, scope="read") == []
    for verb, payload in (("tag.update", {"id": ev.id, "label": "mine"}),
                          ("tag.remove", {"id": ev.id})):
        with pytest.raises(ControlError, match="read-only"):
            s.dispatch(verb, payload, scope="admin", confirm=True)
    with pytest.raises(ControlError, match="newer ferroDAC"):
        s.dispatch("tag.add", {"label": "forged", "kind": EV}, scope="control")
    assert marker_to_dict(mm.raw(ev.id)) == want
    assert [m.kind for m in mm.all()] == ["tag"]


@pytest.mark.ui
def test_tags_csv_never_carries_a_campaign_event(control_surface, tmp_path):
    from ferrodac.core.reading import Reading
    from ferrodac.ui.workspace import SourcePort
    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")
    w.dashboard._sources["dev/x"] = SourcePort("dev/x", "X", "float", "V", "Dev",
                                               "device")
    w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
    mm = w.dashboard.markers
    mm.add(1004.0, "plain tag")
    mm.upsert(_event(t=1006.0, label="campaign open"))
    dest = str(tmp_path / "bundle")
    s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0, "dest": dest},
               scope="control")
    with open(os.path.join(dest, "tags.csv"), encoding="utf-8-sig") as fh:
        text = fh.read()
    assert "plain tag" in text and "campaign open" not in text and EV not in text


@pytest.mark.ui
def test_procedures_and_the_device_tag_sink_never_write_a_campaign_event(
        qapp, make_window):
    from ferrodac.core.tag import Marker, marker_to_dict
    from ferrodac.procedures import ProcedureError
    w = make_window()
    mm = w.dashboard.markers
    ev = _event()
    mm.upsert(ev)
    want = marker_to_dict(_event())
    host = w.procedures
    fed = []
    host.runner.feed_tag = lambda m, local, removed=False: fed.append(m.id)
    host._diff_tags()                                 # a hub arrival: never fed
    assert ev.id not in fed
    with pytest.raises(ProcedureError, match="newer ferroDAC"):
        host._upsert_tag({"id": "p1", "t": T, "kind": EV, "label": "x"})
    with pytest.raises(ProcedureError, match="read-only"):
        host._upsert_tag({"id": ev.id, "t": T, "kind": "result", "label": "x"})
    with pytest.raises(ProcedureError, match="newer ferroDAC"):
        host._upsert_tag({"id": "p2", "t": T, "kind": "result", "label": "x",
                          "projects": [LAB]})
    assert mm.raw("p1") is None and mm.raw("p2") is None
    w._on_device_tag(Marker("d1", T, kind=EV, origin_kind="device"))   # the tag sink
    assert mm.raw("d1") is None
    assert marker_to_dict(mm.raw(ev.id)) == want


@pytest.mark.ui
def test_a_campaign_event_is_never_published_as_a_change_but_kept_in_tags_json(
        qapp, make_window, tmp_path):
    from ferrodac.core.tag import marker_to_dict
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    mm = w.dashboard.markers
    ev = _event()
    mm.upsert(ev)
    sent = []
    w.hub._tagsync = types.SimpleNamespace(publish=lambda m, **kw: sent.append(m.id))
    try:
        w.hub._publish_tag(ev.id)                     # a stray 'local change' signal
    finally:
        w.hub._tagsync = None
    assert sent == []
    w._save_global_tags()
    with open(app_dir / "tags.json", encoding="utf-8") as fh:
        saved = json.load(fh)
    assert marker_to_dict(_event()) in saved
    w.close()
    w2 = make_window(app_dir=app_dir)
    assert marker_to_dict(w2.dashboard.markers.raw(ev.id)) == marker_to_dict(_event())


# -- review round: the Lab's folder is never hidden from the user -----------------
@pytest.mark.ui
def test_the_lab_row_and_a_remembered_lab_say_where_its_folder_is_kept(
        qapp, make_window, tmp_path):
    """A 1.4.0 bench could open the Lab and save runs and layouts in its folder.
    On 1.4.1 that work must not look lost: the Lab row's tooltip names the folder,
    and a start that would have restored the Lab says where it landed instead."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_lab_rec())
    folder = w._project_mgr.hub_copy(LAB).path
    it = _row(w, LAB)
    assert it is not None and folder in it.toolTip(0)
    assert getattr(w, "_lab_notice", "") == ""        # nothing to say on this start
    w.close()
    reg = app_dir / "projects.json"
    data = json.loads(reg.read_text(encoding="utf-8"))
    data["active"] = LAB
    reg.write_text(json.dumps(data), encoding="utf-8")
    w2 = make_window(app_dir=app_dir)
    landed = w2._project_mgr.active
    assert landed is not None and landed.id != LAB
    note = getattr(w2, "_lab_notice", "")
    assert "newer ferroDAC" in note and folder in note and landed.name in note
    assert _pump(qapp, lambda: w2.statusBar().currentMessage() == note, timeout=1.0)


# -- review round: the hub glue's notices about the Lab ----------------------------
@pytest.mark.ui
def test_hub_notices_name_the_lab_as_the_lab_and_offer_no_remove(qapp, make_window):
    w = make_window()
    said = []
    w.hub.notice.connect(said.append)
    w.hub._on_project_gui(_lab_rec(version=2))
    mgr = w._project_mgr
    copy = mgr.hub_copy(LAB)
    # the hub's newer version replaced edits a 1.4.0 session made here offline
    w.hub._say_replaced(copy, ["name"], True, "")
    assert said and LAB_NAME not in said[-1]
    assert "Lab (needs a newer ferroDAC)" in said[-1] and copy.path in said[-1]
    # a 1.4.0 colleague deletes the Lab on the hub; this copy holds offline edits
    with open(os.path.join(os.path.dirname(copy.path), LAB + ".offline"), "w",
              encoding="utf-8") as fh:
        json.dump({"base": 2}, fh)
    w.hub._on_project_gui({"id": LAB, "version": 3, "deleted": True})
    assert mgr.hub_copy(LAB) is copy                  # kept, as today
    assert "Lab (needs a newer ferroDAC)" in said[-1] and copy.path in said[-1]
    assert "Remove" not in said[-1] and LAB_NAME not in said[-1]


# -- review round: the connect-time push and the refusal notices -------------------
@pytest.mark.ui
def test_the_connect_time_push_never_resends_a_campaign_event_tombstone(
        qapp, make_window, monkeypatch):
    """The deployed hub's DeleteTag tombstones over ANY version (it bumps past the
    stored one), so a peer's campaign-event tombstone re-sent from here would delete
    the copy a newer bench re-asserted. Live copies (and every other tag, its
    tombstones included) still go up unchanged."""
    import ferrodac.net as net
    from ferrodac.core.tag import Marker
    from ferrodac.net import docs, projects, samples, tags
    sent = []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

        def publish(self, rec, resync=False):
            sent.append((rec.id, bool(getattr(rec, "deleted", False)), resync))

        def request_stop(self):
            pass

        def join_worker(self, _timeout):
            return True

    for mod, name in ((tags, "HubTagSync"), (samples, "HubSampleSync"),
                      (projects, "HubProjectSync"), (docs, "HubDocSync")):
        monkeypatch.setattr(mod, name, _Fake)
    monkeypatch.setattr(net, "GRPC_AVAILABLE", False)
    w = make_window()
    mm = w.dashboard.markers
    live = _event("e1" * 32)
    mm.upsert(live)
    # a 1.4.0 bench deleted one: the hub's tombstone keeps t/kind/label, no origin
    mm.upsert(Marker("e2" * 32, T, kind=EV, label="campaign close", version=2,
                     deleted=True))
    plain = mm.add(T, "plain")
    gone = mm.add(T, "gone")
    mm.remove(gone)
    try:
        w.hub.connect_to_hub("127.0.0.1:1", False, False)
        tag_ids = {i for i, _d, _r in sent}
        assert live.id in tag_ids and plain in tag_ids and gone in tag_ids
        assert "e2" * 32 not in tag_ids
    finally:
        w.hub.disconnect()


@pytest.mark.ui
def test_a_refusal_about_a_campaign_event_is_logged_never_shown(qapp, make_window):
    w = make_window()
    mm = w.dashboard.markers
    ev = _event()
    mm.upsert(ev)
    shown = []
    w.hub.records_refused.connect(shown.append)
    w.hub._on_record_refused_gui(f"tag:{ev.id}:v1:conflict",
                                 "Your edit to the tag “campaign open” collided …")
    plain = mm.add(T, "plain")
    w.hub._on_record_refused_gui(f"tag:{plain}:v1:conflict",
                                 "Your edit to the tag “plain” collided …")
    w.hub._flush_refusals()
    assert shown == ["Your edit to the tag “plain” collided …"]


# -- review round: the app's own export (toolbar, recording auto-export) -----------
@pytest.mark.ui
def test_the_apps_own_export_never_writes_a_campaign_event_to_tags_csv(
        qapp, make_window, tmp_path):
    from ferrodac.core.reading import Reading
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    if getattr(w, "resolver", None) is None or w._tasks is None:
        pytest.skip("no resolver/task runner in this build")
    w.dashboard._sources["dev/x"] = SourcePort("dev/x", "X", "float", "V", "Dev",
                                               "device")
    w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
    mm = w.dashboard.markers
    mm.add(1004.0, "plain tag")
    mm.upsert(_event(t=1006.0, label="campaign open"))
    dest = str(tmp_path / "bundle")
    done = []
    task = w._export_task(dest, w.dashboard.export_sources(), 1000.0, 1010.0,
                          title="test export", on_ok=done.append,
                          on_fail=done.append)
    assert task is not None
    assert _pump(qapp, lambda: bool(done), timeout=15.0)
    assert isinstance(done[0], dict), done
    with open(os.path.join(dest, "tags.csv"), encoding="utf-8-sig") as fh:
        text = fh.read()
    assert "plain tag" in text and "campaign open" not in text and EV not in text


# -- review round: a user's own tag of the free-text kind stays ordinary -----------
@pytest.mark.ui
def test_a_users_own_tag_of_the_free_text_kind_stays_shown_and_editable(
        qapp, control_surface):
    from qtpy.QtWidgets import QDialog
    from ferrodac.core.tag import Marker
    from ferrodac.ui.docks import _MarkerDialog
    w, s = control_surface
    mm = w.dashboard.markers
    mine = Marker("u1" * 16, T, kind=EV, label="my milestone", origin_kind="user",
                  projects=[w._project_mgr.active.id], version=1)
    mm.upsert(mine)                                   # a 1.4.0 user typed the kind
    assert mm.get(mine.id) is mine and mine.id in [m.id for m in mm.all()]
    assert not mm.is_read_only(mine.id)
    assert mine.id in [d["id"] for d in mm.to_list(include_unparsed=False,
                                                   include_reserved=False)]
    assert mine.id in [d["id"] for d in s.dispatch("tag.list", {"kind": EV},
                                                   scope="read")]
    # editable, keeping its kind: the model, the verb and the dialog
    mm.update(mine.id, label="renamed", kind=EV)
    s.dispatch("tag.update", {"id": mine.id, "comment": "noted"}, scope="admin",
               confirm=True)
    assert (mm.get(mine.id).label, mm.get(mine.id).comment) == ("renamed", "noted")
    dlg = _MarkerDialog("renamed", "", kind=EV)
    try:
        dlg.accept()
        assert dlg.result() == QDialog.DialogCode.Accepted and dlg.refusal() == ""
    finally:
        dlg.deleteLater()
    # … but nothing new takes the kind: not a new tag, not another tag's type
    plain = mm.add(T, "plain")
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mm.update(plain, kind=EV)
    with pytest.raises(ValueError, match="newer ferroDAC"):
        mm.add(T, "new", kind=EV)
    mm.remove(mine.id)                                # and the user may delete it
    assert mm.get(mine.id) is None and mm.raw(mine.id).deleted


# -- review round: a device tag is never filed under the Lab -----------------------
@pytest.mark.ui
def test_the_device_tag_sink_never_files_a_tag_under_the_lab(qapp):
    from ferrodac.core.markers import MarkerModel
    from ferrodac.core.tag import Marker
    mm = MarkerModel()
    assert mm.upsert_local(Marker("d1", T, kind="alarm", origin_kind="device",
                                  projects=[LAB])) is False
    assert mm.upsert_local(Marker("d2", T, kind="alarm", origin_kind="device",
                                  refs=[f"project:{LAB}"])) is False
    assert mm.raw("d1") is None and mm.raw("d2") is None
    assert mm.upsert_local(Marker("d3", T, kind="alarm", origin_kind="device")) is True
