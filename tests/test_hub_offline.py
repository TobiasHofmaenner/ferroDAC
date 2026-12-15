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
