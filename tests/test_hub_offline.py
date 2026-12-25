"""Hub projects stay usable offline (DESIGN §20.1 "a complete, openable local copy
must survive the hub/server dying"): a Disconnect keeps them, a restart lists them
from their cache folders, the navigator says they are offline, and the record of an
offline edit goes up when the hub lists the project again."""

import types

import pytest

pytest.importorskip("qtpy")


def _rec(pid, name, version=1):
    return {"id": pid, "name": name, "version": version, "deleted": False,
            "sources": [], "windows": [], "layouts": {}}


def _row(w, pid) -> str:
    from qtpy.QtCore import Qt
    root = w.navigator._tree.invisibleRootItem()
    for i in range(root.childCount()):
        it = root.child(i)
        if (it.data(0, Qt.ItemDataRole.UserRole) or {}).get("id") == pid:
            return it.text(0)
    return ""


def _inert_hub_client():
    """Stands in for a hub stream client (makes the hub look connected)."""
    return types.SimpleNamespace(request_stop=lambda: None,
                                 join_worker=lambda timeout=None: True)


@pytest.mark.ui
def test_disconnect_keeps_hub_projects_and_a_restart_lists_them_offline(
        qapp, make_window, tmp_path):
    """A Disconnect used to forget every hub project (they vanished, with their
    unpublished work); a restart listed none until the hub connected, and the hub's
    older copy then overwrote the locally bumped one. Now the active hub project
    stays (offline) through both, and its offline edit goes up on the next connect."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    mgr = w._project_mgr
    w.hub._on_project_gui(_rec("hubX", "Shared X", version=2))
    w._switch_project("hubX")
    assert mgr.active.id == "hubX"
    assert _row(w, "hubX") and "offline" not in _row(w, "hubX")
    w.hub.disconnect()                                   # an explicit Disconnect
    assert mgr.get("hubX") is not None and mgr.active.id == "hubX"
    assert _row(w, "hubX").endswith("offline")
    mgr.active.set_git_remote("https://git.example/o/hubX.git")
    acts = dict(w.navigator._actions_for({"t": "project", "id": "hubX"}))
    assert "⬇ Clone…" in acts and acts["⬇ Clone…"] is None   # needs the hub's credential
    mgr.active.rename("Renamed while away")              # an offline edit (no link:
    w._republish_active_if_hub()                         # its record cannot go up)
    w.close()

    w2 = make_window(app_dir=app_dir)                    # restart, no hub
    mgr2 = w2._project_mgr
    hp = mgr2.active
    assert hp.id == "hubX" and hp.is_hub and hp.name == "Renamed while away"
    assert hp.version > 2
    assert _row(w2, "hubX").endswith("offline")
    # the hub connects and lists the project at its OLDER version: ours goes up
    w2.hub._viewer = _inert_hub_client()
    pushed = []
    w2.hub.publish_project = pushed.append
    w2.hub._on_project_gui(_rec("hubX", "Shared X", version=2))
    assert len(pushed) == 1
    assert pushed[0]["version"] == hp.version and pushed[0]["name"] == "Renamed while away"
    assert mgr2.active is hp and hp.name == "Renamed while away"
    assert "offline" not in _row(w2, "hubX")
    acts = dict(w2.navigator._actions_for({"t": "project", "id": "hubX"}))
    assert callable(acts["⬇ Clone…"])
    # our own echo, or a newer version from the hub, publishes nothing more
    w2.hub._on_project_gui(dict(pushed[0]))
    w2.hub._on_project_gui(_rec("hubX", "Newer", version=hp.version + 1))
    assert len(pushed) == 1 and hp.name == "Newer"


@pytest.mark.ui
def test_collaborate_waits_for_the_hub_to_list_an_offline_project(
        qapp, make_window, tmp_path):
    """An offline copy has no doc room while the connected hub has not listed it
    (it may be gone from that hub); once listed, the open README gets its room."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("hubX", "Shared X"))
    w._switch_project("hubX")
    w.close()
    w2 = make_window(app_dir=app_dir)                    # restart: hubX offline
    pytest.importorskip("qtpy.QtWebEngineWidgets")
    w2._ensure_docs_view()
    dv = w2._docs_view
    assert dv is not None
    w2._open_active_doc()
    assert dv.path and dv.path.endswith("README.md")
    w2.hub._viewer = _inert_hub_client()                 # connected …
    w2._refresh_doc_collab()
    assert dv._doc_id is None                            # … but hubX not listed yet
    w2.hub.publish_project = lambda rec: None
    w2.hub._on_project_gui(_rec("hubX", "Shared X"))     # the hub lists it
    assert dv._doc_id == "hubX::README.md" and dv._collab is w2.hub


@pytest.mark.ui
def test_an_echo_of_an_earlier_publish_does_not_republish(qapp, make_window):
    """While connected, two quick edits publish v2 then v3; the hub's echo of v2
    arrives after v3 was sent. That older record is not "edits the hub never got"
    (v3 is on its way), so nothing is published again. After a Disconnect the
    sync's pending records are gone: an older record then does publish ours."""
    w = make_window()
    sent = []
    sync = types.SimpleNamespace(publish=lambda rec: sent.append(dict(rec)),
                                 unanswered=lambda: False,
                                 request_stop=lambda: None,
                                 join_worker=lambda timeout=None: True)
    w.hub._projsync = sync
    w.hub._viewer = _inert_hub_client()
    mgr = w._project_mgr
    w.hub._on_project_gui(_rec("hubX", "Shared X", version=1))
    hp = mgr.get("hubX")
    w._republish_if_hub(hp)                               # v2
    w._republish_if_hub(hp)                               # v3
    assert [r["version"] for r in sent] == [2, 3]
    w.hub._on_project_gui(dict(sent[0]))                  # the echo of v2
    assert [r["version"] for r in sent] == [2, 3] and hp.version == 3
    w.hub.disconnect()
    hp.bump()                                             # v4, offline: not sent
    assert len(sent) == 2
    w.hub._projsync = sync                                # a new link
    w.hub._viewer = _inert_hub_client()
    w.hub._on_project_gui(dict(sent[1]))                  # the hub holds v3
    assert [r["version"] for r in sent] == [2, 3, 4]


def _pump(qapp, cond, timeout=10.0) -> bool:
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(cond())


def _recording_sync(sent):
    """A project channel that records what is published (and looks connected)."""
    return types.SimpleNamespace(publish=lambda rec: sent.append(dict(rec)),
                                 unanswered=lambda: False,
                                 request_stop=lambda: None,
                                 join_worker=lambda timeout=None: True)


@pytest.mark.ui
def test_an_offline_copy_is_published_only_once_the_connected_hub_lists_it(
        qapp, make_window, tmp_path):
    """Every hub_cache folder is listed at startup, for every hub ever used. An
    ordinary edit to one the CONNECTED hub does not list (another hub's project,
    or one deleted there whose tombstone has not arrived yet) must not publish
    it: that sent hub A's project to hub B (provisioned, sent to every member,
    its history pushed), and brought a deleted project back on the hub. It goes
    up once the hub lists it at an older version; a tombstone never publishes."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("fromA", "Hub A's project", version=5))
    w.hub._on_project_gui(_rec("gone", "Deleted on the hub", version=3))
    w._switch_project("fromA")
    w.close()

    w2 = make_window(app_dir=app_dir)                    # restart, then a link comes up
    mgr = w2._project_mgr
    sent, notices = [], []
    w2.hub.notice.connect(notices.append)
    w2.hub._projsync = _recording_sync(sent)
    w2.hub._viewer = _inert_hub_client()
    assert mgr.active.id == "fromA" and not mgr.is_on_hub("fromA")
    # ordinary edits: the channel lens, a named layout, a bookmark on another
    # project, a rename through the local API (all through the republish helpers)
    mgr.active.set_sources([{"key": "dev/ch1"}])
    w2._republish_active_if_hub()
    w2._write_session(mgr.active.layout_path("Bench"))
    w2._republish_active_if_hub()
    gone = mgr.get("gone")
    gone.add_window("w", 1.0, 2.0)
    w2._republish_if_hub(gone)
    gone.rename("Renamed")
    w2._republish_if_hub(gone)                           # (what project.rename calls)
    assert sent == []
    w2.hub._on_project_gui(_rec("onB", "Hub B's own", version=1))   # the hub's list
    w2._republish_active_if_hub()
    assert sent == []
    # the tombstone: never published; the copy holds offline edits, so it is kept
    w2.hub._on_project_gui({**_rec("gone", "", version=4), "deleted": True})
    assert sent == []
    assert mgr.get("gone") is not None and not mgr.is_on_hub("gone")
    assert len(notices) == 1 and "deleted on the hub" in notices[0]
    assert "kept here" in notices[0]
    assert _pump(qapp, lambda: "deleted on the hub" in w2.statusBar().currentMessage())
    w2.hub._on_project_gui({**_rec("gone", "", version=4), "deleted": True})  # again
    assert len(notices) == 1 and sent == []
    # the hub lists fromA at an older version: ours goes up, once
    fa = mgr.get("fromA")
    w2.hub._on_project_gui(_rec("fromA", "Hub A's project", version=5))
    assert [(r["id"], r["version"]) for r in sent] == [("fromA", fa.version)]
    assert sent[0]["sources"] == ["dev/ch1"] and "Bench" in sent[0]["layouts"]
    w2.hub._on_project_gui(_rec("fromA", "Hub A's project", version=5))   # again
    assert len(sent) == 1
    w2.hub._on_project_gui(dict(sent[0]))                # our echo settles it
    assert mgr.offline_base("fromA") is None
    w2._republish_active_if_hub()                        # live now: an edit goes up
    assert [r["id"] for r in sent] == ["fromA", "fromA"]


@pytest.mark.ui
def test_a_deleted_project_without_offline_edits_is_hidden_for_good(
        qapp, make_window, tmp_path):
    """A tombstone for a cached copy with nothing unsent hides it (its folder is
    kept): it does not come back at the next start. Deleted while ACTIVE, the app
    saves its session into that folder and lands on another project (it used to
    be left with no active project); the status bar says where the folder is."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("gone", "Deleted on the hub", version=3))
    w._switch_project("gone")
    folder = w._project_mgr.get("gone").path
    w.close()

    w2 = make_window(app_dir=app_dir)
    mgr = w2._project_mgr
    assert mgr.active.id == "gone"
    w2.hub._projsync = _recording_sync([])
    w2.hub._viewer = _inert_hub_client()
    notices = []
    w2.hub.notice.connect(notices.append)
    import os
    working = mgr.active.working_path
    if os.path.exists(working):
        os.remove(working)
    w2.hub._on_project_gui({**_rec("gone", "", version=4), "deleted": True})
    assert mgr.get("gone") is None
    assert mgr.active is not None and mgr.active.id != "gone"
    assert len(notices) == 1 and folder in notices[0]
    assert "gone" not in w2.navigator.project_ids()
    assert os.path.isfile(os.path.join(folder, "project.json"))
    assert os.path.isfile(working)                       # its session, saved there
    w2.close()

    w3 = make_window(app_dir=app_dir)                    # the next start: not listed
    assert w3._project_mgr.get("gone") is None
    assert w3._project_mgr.active is not None
    # a hub listing it again brings it back
    w3.hub._on_project_gui(_rec("gone", "Back", version=6))
    assert w3._project_mgr.get("gone").name == "Back"


@pytest.mark.ui
def test_remove_hides_an_offline_copy_and_is_off_for_a_listed_one(
        qapp, make_window, tmp_path, monkeypatch):
    """⌫ Remove did nothing for a hub project. For a copy the connected hub does
    not list (another hub's, say) it now hides it for good (folder kept); for
    one the hub lists it is disabled (the hub's to keep or delete)."""
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("fromA", "Hub A's project", version=2))
    w.hub._on_project_gui(_rec("onB", "Hub B's", version=1))
    w._switch_project("fromA")
    w.close()
    w2 = make_window(app_dir=app_dir)
    mgr = w2._project_mgr
    w2.hub._viewer = _inert_hub_client()
    w2.hub._projsync = _recording_sync([])
    w2.hub._on_project_gui(_rec("onB", "Hub B's", version=1))
    acts = dict(w2.navigator._actions_for({"t": "project", "id": "onB"}))
    assert acts["⌫ Remove"] is None
    acts = dict(w2.navigator._actions_for({"t": "project", "id": "fromA"}))
    assert callable(acts["⌫ Remove"])
    monkeypatch.setattr(w2, "_confirm", lambda text: True)
    folder = mgr.get("fromA").path
    acts["⌫ Remove"]()
    assert mgr.get("fromA") is None and mgr.active is not None
    assert mgr.active.id != "fromA"
    import os
    assert os.path.isfile(os.path.join(folder, "project.json"))
    w2.close()
    w3 = make_window(app_dir=app_dir)
    assert w3._project_mgr.get("fromA") is None


@pytest.mark.ui
def test_the_hubs_newer_version_replacing_offline_edits_is_kept_and_said(
        qapp, make_window, tmp_path, caplog):
    """A bench saved a named layout offline (v3 → v4), then restarted; meanwhile a
    colleague made two edits (v5, a new name). Applying v5 deleted the layout file
    — nothing logged, nothing shown. The hub's version still wins, but the offline
    state is committed to the project history first, a WARNING is logged and the
    status bar says what was replaced. The layout, made here after the last hub
    record arrived, is not v5's to delete: it stays, is not named, and goes up at
    once in a record on top of v5 (the publish its save would have made): it
    reaches every bench, and no bench re-applying v5 deletes it."""
    import logging
    import os
    import subprocess
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("hubX", "Shared X", version=3))
    w._switch_project("hubX")
    w.hub.disconnect()
    p = w._project_mgr.active
    layout = p.layout_path("Bench_offline")
    w._write_session(layout)
    w._republish_active_if_hub()                         # offline: noted, not sent
    assert p.version == 4 and w._project_mgr.offline_base("hubX") == 3
    w.close()

    w2 = make_window(app_dir=app_dir)
    mgr = w2._project_mgr
    sent, notices = [], []
    w2.hub.notice.connect(notices.append)
    w2.hub._projsync = _recording_sync(sent)
    w2.hub._viewer = _inert_hub_client()
    hp = mgr.get("hubX")
    with caplog.at_level(logging.WARNING, logger="ferrodac.hubclient"):
        w2.hub._on_project_gui(_rec("hubX", "Shared X (colleague)", version=5))
        assert os.path.exists(layout)                    # held until the commit ran
        assert _pump(qapp, lambda: hp.name == "Shared X (colleague)")
    assert hp.version == 6 and "Bench_offline" in hp.layouts()
    assert os.path.exists(layout)
    # (the switch made "Default" here too, never published: it goes up with it)
    assert [(r["version"], r["name"], sorted(r["layouts"])) for r in sent] == [
        (6, "Shared X (colleague)", ["Bench_offline", "Default"])]
    assert mgr.offline_base("hubX") is None and mgr.is_on_hub("hubX")
    assert len(notices) == 1
    assert "replaced changes made here offline (name)" in notices[0]
    assert "layout" not in notices[0] and "project history" in notices[0]
    assert any("replaced changes made here offline" in r.getMessage()
               for r in caplog.records)
    # the offline state is in the folder's history
    show = subprocess.run(["git", "-C", hp.path, "log", "--name-only", "--format=%s"],
                          capture_output=True, text=True, check=True).stdout
    assert "layouts/Bench_offline.json" in show


@pytest.mark.ui
def test_an_older_hub_version_from_a_colleague_also_wins_over_offline_edits(
        qapp, make_window, tmp_path):
    """Both sides edited, ours more often: the hub's (lower) version is no longer
    overwritten by ours on the hub (the colleague's edit lost there, silently);
    the hub wins here too, ours kept. With no commit possible (no keeper) the
    replaced record is saved beside the folder instead, and the message says so.
    (The layout the switch made here, never published, is kept and goes up on top
    of the hub's version.)"""
    import json
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    w.hub._on_project_gui(_rec("hubX", "Shared X", version=3))
    w._switch_project("hubX")
    w.hub.disconnect()
    p = w._project_mgr.active
    for name in ("one", "two", "three"):
        p.rename(name)
        w._republish_active_if_hub()                     # v4, v5, v6 offline
    w.close()

    w2 = make_window(app_dir=app_dir)
    mgr = w2._project_mgr
    sent, notices = [], []
    w2.hub.notice.connect(notices.append)
    w2.hub._projsync = _recording_sync(sent)
    w2.hub._viewer = _inert_hub_client()
    w2.hub._keep_offline = None                          # no git: the fallback
    w2.hub._on_project_gui(_rec("hubX", "Colleague's", version=4))
    hp = mgr.get("hubX")
    assert hp.name == "Colleague's" and hp.version == 5
    assert [(r["version"], r["name"], sorted(r["layouts"])) for r in sent] == [
        (5, "Colleague's", ["Default"])]
    assert len(notices) == 1
    assert "replaced changes made here offline (name" in notices[0]
    saved = notices[0].split("saved in ", 1)[1].rstrip(".")
    with open(saved, encoding="utf-8") as fh:
        assert json.load(fh)["name"] == "three"
    # the hub unchanged since the offline edits started → ours goes up instead
    hp.rename("mine")
    w2.hub.disconnect()
    w2._republish_active_if_hub()                        # v5 on top of 4, offline
    w2.hub._projsync = _recording_sync(sent)
    w2.hub._viewer = _inert_hub_client()
    w2.hub._on_project_gui(_rec("hubX", "Colleague's", version=4))
    assert [r["name"] for r in sent] == ["Colleague's", "mine"] and hp.name == "mine"


@pytest.mark.ui
def test_the_active_project_syncs_at_once_when_the_hub_lists_it_again(
        qapp, make_window, monkeypatch):
    """Hub projects go live only once the hub sends them, after the link's own
    "connect" nudge found nothing eligible; the record nudge that follows is
    throttled, so a Disconnect + Connect within the cooldown left the active
    project's git sync waiting up to a period. Going live is a connect nudge."""
    w = make_window()
    touches = []
    monkeypatch.setattr(w._project_sync, "touch",
                        lambda pid, reason="": touches.append((pid, reason)))
    w.hub._viewer = _inert_hub_client()
    w.hub._projsync = _recording_sync([])
    w.hub._on_project_gui(_rec("hubX", "Shared X"))
    w._switch_project("hubX")
    w.hub.disconnect()
    touches.clear()
    w.hub._viewer = _inert_hub_client()
    w.hub._projsync = _recording_sync([])
    w.hub._on_project_gui(_rec("hubX", "Shared X"))      # listed again
    w.hub._on_project_gui(_rec("hubX", "Shared X", version=2))
    assert touches == [("hubX", "connect"), ("hubX", "records")]
