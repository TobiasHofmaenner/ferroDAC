"""The chip and the three actions on the panel arrangement (DESIGN §8.5.6, §8.5.10;
PR 14c), on the real MainWindow.

The chip's three states and their tooltips, View ▸ Arrangement and the navigator's
entries (each disabled one says why), Share arrangement (its own writer: only the
arrangement and its blobs change; the questions; the refusals; the one retry after
a dropped same-version publish), Save arrangement as new layout (Q-A2), Reset, Undo
reset and Back to my arrangement (Q-A1), Show the shared arrangement now, the
full-screen pill, the one-time status line, the layout in the window title and the
four local API verbs with their reach texts.
"""

import json
import os
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core import arrangement as A  # noqa: E402
from ferrodac.core.layoutbase import safe_canonical  # noqa: E402
from tests.test_arrangement_shared import (K0, K1, LAYOUT, OLD, PID, L,  # noqa: E402
                                           _autosave, _bench, _file, _gesture, _key,
                                           _open, _pump, _read, _same, _shown, _t,
                                           _write)

from tests.test_shared_layout_binding import _kept_aside  # noqa: E402

pytestmark = pytest.mark.ui

GROUPED = {"panels": [{"id": "chart-1", "kind": "chart", "title": "Pressure"},
                      {"id": "group-3", "kind": "group", "title": "Turbo",
                       "state": {}},
                      {"id": "chart-4", "kind": "chart", "title": "Speed",
                       "group": "group-3"},
                      {"id": "chart-5", "kind": "chart", "title": "Current",
                       "group": "group-3"}],
           "detectors": [], "processors": [], "routes": {}, "default_sink": "chart-1"}


def _gt(outer, inner):
    return {"format": 1,
            "areas": {"top": {"size": 1.0, "node": {
                "split": "h", "sizes": list(outer),
                "items": [{"panel": "chart-1"}, {"panel": "group-3"}]}}},
            "groups": {"group-3": {"areas": {"top": {"size": 1.0, "node": {
                "split": "h", "sizes": list(inner),
                "items": [{"panel": "chart-4"}, {"panel": "chart-5"}]}}}}}}


KG, LG = _gt((0.4, 0.6), (0.5, 0.5)), _gt((0.4, 0.6), (0.25, 0.75))
T2, T3 = "2026-11-02T09:00:00Z", "2026-11-03T09:00:00Z"


def _drag(qapp, w, dx=80):
    """A real drag of the separator right of chart-1, sent through the window as
    a real click is; waits until the gesture is taken."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    area = w.workspace
    g = area.panel_docks()["chart-1"].geometry()
    p = area.mapTo(w, QPoint(g.x() + g.width() + 2, g.y() + g.height() // 2))
    win = w.windowHandle()
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
    for i in range(1, 7):
        QTest.mouseMove(win, QPoint(p.x() + dx * i // 6, p.y()))
        _pump(qapp, timeout=0.02)
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       QPoint(p.x() + dx, p.y()))
    _pump(qapp, lambda: not w._arranger.busy, timeout=3.0)
    _pump(qapp, timeout=0.05)


def _state(w):
    return w._arr_actions.refresh()["state"]


def _entries(w, chip=False):
    return {text: (enabled, tip) for text, tip, enabled, _fn
            in w._arr_actions.entries(chip=chip)}


def _home(w):
    return [q.id for q in w._project_mgr.projects() if q.id != w._project_mgr.active.id][0]


def _switch_away_and_back(qapp, w):
    pid = w._project_mgr.active.id
    w._switch_project(_home(w))
    w.statusBar().clearMessage()
    w._switch_project(pid)
    _pump(qapp, timeout=0.2)


def _commits(w, monkeypatch):
    made = []
    monkeypatch.setattr(w, "_commit_project",
                        lambda message, say=None: made.append(message))
    return made


# -- the chip (DESIGN §8.5.6) --------------------------------------------------------

def test_the_chip_shows_each_state_with_its_tooltip(qapp, make_window, tmp_path):
    """Hidden while the shared arrangement is on screen; a real drag lights "changed
    here"; a newer Share arriving while the layout is open is not applied (the
    screen stays) and turns it to "· newer shared one"; after a Reset a further
    arrival shows "Shared arrangement updated", whose menu offers Show the shared
    arrangement now."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    chip = w._arr_actions.chip
    assert _state(w) == "" and not chip.isVisibleTo(w)
    _drag(qapp, w)
    assert _state(w) == "changed" and chip.isVisibleTo(w)
    assert chip.text() == "Arrangement changed here"
    assert ("This bench's panel arrangement of “Main” differs from the shared one. "
            "Only this bench sees it.") in chip.toolTip()
    mine = _shown(w)
    hub.put({"Main": _file(key=_key(K1, at=T2, by="LABOR-2"))})     # a colleague Shares
    _pump(qapp, timeout=0.1)
    assert _same(_shown(w), mine)                                    # not applied now
    assert chip.text() == "Arrangement changed here · newer shared one"
    assert "LABOR-2 shared a newer arrangement of “Main” on 2 Nov" in chip.toolTip()
    assert w.statusBar().currentMessage() == (
        "LABOR-2 shared a new arrangement of “Main”. It shows the next time you open it.")
    assert list(_entries(w, chip=True)) == ["Share arrangement",
                                            "Save arrangement as new layout…",
                                            "Reset to the shared arrangement"]
    assert w._arr_actions.reset().startswith("Arrangement reset to the shared one")
    assert _same(_shown(w), K1) and _state(w) == "" and not chip.isVisibleTo(w)
    hub.put({"Main": _file(key=_key(OLD, at=T3, by="LABOR-3"))})
    _pump(qapp, timeout=0.1)
    assert _same(_shown(w), K1)
    assert chip.isVisibleTo(w) and chip.text() == "Shared arrangement updated"
    assert chip.toolTip().startswith(
        "LABOR-3 shared a new arrangement of “Main” on 3 Nov. It shows the next time "
        "you open “Main”.")
    entries = _entries(w, chip=True)
    assert list(entries) == ["Show the shared arrangement now"] and entries[
        "Show the shared arrangement now"][0]
    w.statusBar().clearMessage()
    w._arr_actions.on_arrival(PID)                                   # said once only
    assert w.statusBar().currentMessage() == ""
    text = w._arr_actions.reset()                                    # Show it now
    assert text.startswith("Showing the arrangement of “Main” that LABOR-3 shared on 3 Nov")
    assert _same(_shown(w), OLD) and _state(w) == ""
    store = w._arrangement_store()
    assert store.local("Main") is None and store.before("Main")["why"] == "reset"


def test_a_drag_out_and_back_leaves_the_chip_out(qapp, make_window, tmp_path):
    """A drag that comes back to where it started (within the chip's 0.5-point
    tolerance) leaves no arrangement of this bench's: the chip goes out."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _drag(qapp, w, 60)
    assert _state(w) == "changed"
    _drag(qapp, w, -60)
    assert _state(w) == ""
    _autosave(w)
    assert w._arrangement_store().local("Main") is None


def test_a_solo_project_has_no_chip_and_view_arrangement_says_why(
        qapp, make_window, tmp_path):
    """A project only this computer uses (no hub, no git remote) has no chip and
    no Share or Reset (Q-A6): its layouts hold their arrangement directly. View ▸
    Arrangement says so; Save arrangement as new layout stays."""
    w = _bench(qapp, make_window, tmp_path / "A")
    p = w._project_mgr.track(str(tmp_path / "Solo"), "Solo")
    os.makedirs(p.layouts_dir, exist_ok=True)
    _write(p.layout_path("Main"), _file(key=_key(K0)))
    w._switch_project(p.id)
    _pump(qapp, timeout=0.2)
    _drag(qapp, w)
    assert _state(w) == "" and not w._arr_actions.chip.isVisibleTo(w)
    e = _entries(w)
    assert e["Share arrangement"][0] is False
    assert "a project only this computer uses" in e["Share arrangement"][1]
    assert e["Reset to the shared arrangement"][0] is False
    assert e["Save arrangement as new layout…"][0] is True
    assert "“Main” stays as it is" in e["Save arrangement as new layout…"][1]
    from ferrodac.ui.arrangement_actions import Refused
    with pytest.raises(Refused, match="only this computer uses"):
        w._arr_actions.share()
    with pytest.raises(Refused, match="only this computer uses"):
        w._arr_actions.reset()
    store = w._arrangement_store()                  # an arrangement kept at an open
    store.set_before("Main", L, "file changed")     # (the file was written elsewhere)
    assert _entries(w)["Back to my arrangement"][0]
    w._arr_actions.restore_before()                 # …is back, and in the layout file
    assert _same(_shown(w), L) and _same(_read(p.layout_path("Main"))["arrangement"], L)


# -- View ▸ Arrangement and the navigator --------------------------------------------

def test_view_arrangement_and_the_navigator_offer_the_entries_with_their_reach(
        qapp, make_window, tmp_path):
    """View ▸ Arrangement always lists the entries; one that does not apply is
    disabled and its tooltip says why. The open layout's context menu in the
    Workspace navigator has the same entries in an Arrangement submenu."""
    from qtpy.QtWidgets import QMenu
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    view = [m for m in w.menuBar().findChildren(QMenu) if m.title() == "Arrangement"]
    assert view and view[0] is w.arrangement_menu
    w.arrangement_menu.aboutToShow.emit()
    acts = {a.text(): a for a in w.arrangement_menu.actions()}
    assert list(acts) == ["Share arrangement", "Save arrangement as new layout…",
                          "Reset to the shared arrangement", "Back to my arrangement"]
    assert not acts["Share arrangement"].isEnabled()
    assert "there is nothing of yours to share" in acts["Share arrangement"].toolTip()
    assert acts["Save arrangement as new layout…"].isEnabled()
    assert acts["Save arrangement as new layout…"].toolTip() == (
        "Adds a layout everyone can open. Nobody's dashboard changes; this window "
        "switches to the new layout.")
    assert not acts["Reset to the shared arrangement"].isEnabled()
    assert "already shows the shared arrangement" in acts[
        "Reset to the shared arrangement"].toolTip()
    assert not acts["Back to my arrangement"].isEnabled()
    _drag(qapp, w)
    w.arrangement_menu.aboutToShow.emit()
    acts = {a.text(): a for a in w.arrangement_menu.actions()}
    assert acts["Share arrangement"].isEnabled()
    assert acts["Share arrangement"].toolTip() == (
        "Colleagues on ferroDAC 1.4.3 or newer see it the next time they open “Main”.")
    assert acts["Reset to the shared arrangement"].isEnabled()
    assert "This bench only." in acts["Reset to the shared arrangement"].toolTip()
    nav = w.navigator
    menu = QMenu()
    sub = nav._add_arrangement_menu(menu, {"t": "layout", "path": p.layout_path("Main"),
                                           "active": True})
    assert sub is not None and sub.title() == "Arrangement"
    assert [(a.text(), a.isEnabled(), a.toolTip()) for a in sub.actions()] == [
        (a.text(), a.isEnabled(), a.toolTip()) for a in w.arrangement_menu.actions()]
    other = QMenu()                                  # a layout that is not open: none
    assert nav._add_arrangement_menu(
        other, {"t": "layout", "path": "x", "active": False}) is None
    assert other.actions() == []


def test_share_is_offered_before_anyone_has_shared(qapp, make_window, tmp_path):
    """Q-A9: a layout whose shared arrangement is not from a key yet (1.4.2's
    files) shows no chip, but View ▸ Arrangement ▸ Share arrangement is enabled,
    and its tooltip says what it stores."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file()})
    assert _state(w) == ""
    enabled, tip = _entries(w)["Share arrangement"]
    assert enabled and tip.startswith(
        "Store this arrangement of “Main” for everyone. It has none saved for every "
        "screen size yet.")


# -- Share arrangement (DESIGN §8.5.6) -----------------------------------------------

def test_share_writes_only_the_arrangement_and_its_blobs(
        qapp, make_window, tmp_path, monkeypatch):
    """Share's own writer: the file differs only in ``arrangement``,
    ``dock.workspace`` and the group's ``state["dock"]`` (blobs that match the
    key); the canonical content is unchanged; one publish and one commit; this
    bench's ``local`` is null and the content note keeps its values."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub",
                      {"Main": _file(GROUPED, key=_key(KG), x=1)})
    path = p.layout_path("Main")
    _gesture(w, LG)
    assert _state(w) == "changed"
    before = _read(path)
    sent = len(hub.published[w])
    note = (w._layout_on_disk, w._layout_baseline, w._layout_wrote)
    commits = _commits(w, monkeypatch)
    text = w._arr_actions.share()
    assert text == ("Arrangement of “Main” shared. Colleagues on ferroDAC 1.4.3 or "
                    "newer see it the next time they open it.")
    after = _read(path)
    assert len(hub.published[w]) == sent + 1 and commits == ["Layout arrangement: Main"]
    assert safe_canonical(after["layout"]) == safe_canonical(before["layout"])
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {"arrangement", "dock", "layout"}
    assert {k for k in after["dock"] if after["dock"][k] != before["dock"].get(k)} == {
        "workspace"}
    groups = [e for e in after["layout"]["panels"] if e["kind"] == "group"]
    rest = [dict(e, state={k: v for k, v in (e.get("state") or {}).items() if k != "dock"})
            for e in after["layout"]["panels"]]
    old_rest = [dict(e, state={k: v for k, v in (e.get("state") or {}).items()
                               if k != "dock"}) for e in before["layout"]["panels"]]
    assert rest == old_rest and groups[0]["state"]["dock"]
    assert after["x"] == 1 and list(after)[-1] == "arrangement"
    key = after["arrangement"]
    assert _same(key, LG) and key["shared_by"] and A.parse_stamp(key["shared_at"])
    decoded, _ = A.tree_from_session(after)      # the Legacy copy matches the key
    assert A.diff(A.fit(decoded, w._arranger.panel_rows()), LG, tol_pp=1.0) == []
    store = w._arrangement_store()
    assert store.local("Main") is None and store.shared_info("Main")["from"] == "key"
    assert (w._layout_on_disk, w._layout_baseline, w._layout_wrote) == note
    assert _state(w) == ""
    hub.deliver()
    _switch_away_and_back(qapp, w)                   # no "changed" anything
    assert _same(_shown(w), LG) and "arrangement" not in w.statusBar().currentMessage()


@pytest.mark.parametrize("why", ["no layout", "unreadable", "not loaded", "missing"])
def test_share_is_refused_on_the_error_paths(qapp, make_window, tmp_path, monkeypatch,
                                             why):
    """Share says why, and writes and publishes nothing, when no shared layout is
    bound, when the file cannot be read, when the dashboard did not load the bound
    file (§8.2's error path, ``_loaded_from``), or when the file is gone."""
    from ferrodac.ui.arrangement_actions import Refused
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    path = p.layout_path("Main")
    _gesture(w, L)
    sent = len(hub.published[w])
    if why == "no layout":
        w._active_layout_path = None
        match = "No layout of this project is open"
    elif why == "unreadable":
        real = open

        def locked(file, mode="r", *a, **k):
            if os.fspath(file) == path and "r" in mode:
                raise PermissionError(13, "locked by another program")
            return real(file, mode, *a, **k)
        monkeypatch.setattr("builtins.open", locked)
        match = "could not be read \\(.*locked"
    elif why == "not loaded":
        w._layout_on_disk = None
        match = "is not the one in “Main”"
    else:
        os.remove(path)
        match = "no longer in the project"
    with pytest.raises(Refused, match=match):
        w._arr_actions.share()
    monkeypatch.undo()
    assert len(hub.published[w]) == sent
    if why != "missing":
        assert _same(_read(path)["arrangement"], K0)
    w._active_layout_path = path
    if why == "not loaded":
        assert not _entries(w)["Share arrangement"][0]


def test_share_while_the_file_holds_a_colleagues_newer_content(
        qapp, make_window, tmp_path):
    """A colleague's content arrived in the file while this dashboard still shows
    the older one. Share writes the arrangement into the file and keeps their
    content; the next reopen shows their content (the content note was not moved
    on) and keeps no copy aside."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    _autosave(w)
    theirs = _file(key=_key(K0))
    theirs["layout"]["panels"][0]["title"] = "Pressure (theirs)"
    hub.put({"Main": theirs})
    _pump(qapp, timeout=0.1)
    assert w.dashboard.panel("chart-1").title == "Pressure"
    w._arr_actions.share()
    data = _read(p.layout_path("Main"))
    assert data["layout"]["panels"][0]["title"] == "Pressure (theirs)"
    assert _same(data["arrangement"], L)
    hub.deliver()
    _switch_away_and_back(qapp, w)
    assert w.dashboard.panel("chart-1").title == "Pressure (theirs)"
    assert _same(_shown(w), L)
    assert _kept_aside(p) == []
    assert "kept" not in w.statusBar().currentMessage()


@pytest.mark.parametrize("answer", ["cancel", "replace", "theirs"])
def test_share_asks_when_a_newer_shared_arrangement_is_in_the_file(
        qapp, make_window, tmp_path, answer):
    """Someone Shared while this layout was open: Share asks "Replace it for
    everyone with yours?" with [Show theirs] [Replace] [Cancel]. Show theirs is
    Reset."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    hub.put({"Main": _file(key=_key(K1, at=T2, by="LABOR-2"))})
    _pump(qapp, timeout=0.1)
    asked = []
    w._arr_actions.ask = lambda text, theirs: (asked.append((text, theirs)), answer)[1]
    w._arr_actions.share()
    assert asked == [("LABOR-2 shared a newer arrangement of “Main” on 2 Nov. Replace "
                      "it for everyone with yours?", True)]
    key = _read(p.layout_path("Main"))["arrangement"]
    if answer == "cancel":
        assert _same(key, K1) and _same(_shown(w), L)
    elif answer == "replace":
        assert _same(key, L) and A.parse_stamp(key["shared_at"]) > A.parse_stamp(T2)
    else:
        assert _same(key, K1) and _same(_shown(w), K1)
        assert w._arrangement_store().before("Main")["why"] == "reset"


def test_share_asks_before_replacing_an_arrangement_it_cannot_read(
        qapp, make_window, tmp_path):
    from ferrodac.ui.arrangement_actions import Refused
    later = {**_key(K0), "format": 2, "new": [1]}
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=later)})
    _gesture(w, L)
    asked = []
    w._arr_actions.ask = lambda text, theirs: (asked.append((text, theirs)), "cancel")[1]
    w._arr_actions.share()
    assert asked == [("“Main” has an arrangement this version cannot read. Replace it "
                      "for everyone?", False)]
    assert _read(p.layout_path("Main"))["arrangement"] == later
    with pytest.raises(Refused, match="cannot read.*replace: true"):
        w._arr_actions.share(ask=False)
    w._arr_actions.share(replace=True, ask=False)
    assert _same(_read(p.layout_path("Main"))["arrangement"], L)


def test_share_waits_for_a_running_sync(qapp, make_window, tmp_path, monkeypatch):
    w, hub, p = _open(qapp, make_window, tmp_path, "git-remote",
                      {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    running = {p.id}
    monkeypatch.setattr(w._project_sync, "running", lambda pid: pid in running)
    text = w._arr_actions.share()
    assert "once the project sync has finished" in text
    assert _same(_read(p.layout_path("Main"))["arrangement"], K0)
    running.clear()
    w._on_sync_state(p.id)
    assert _same(_read(p.layout_path("Main"))["arrangement"], L)


def test_the_retry_runs_once_after_a_dropped_same_version_publish(
        qapp, make_window, tmp_path):
    """The hub drops a publish whose version equals the one it holds, and the
    client never sees that: a colleague's record of that version then replaces the
    sharer's file. The Share is written into it and published once more, and only
    once: a later record without it is left alone (no ping-pong with older
    benches)."""
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    v = hub.record["version"]
    theirs = _file()                                  # a 1.4.2 bench's write: no key
    theirs["layout"]["panels"][1]["title"] = "Temperature (theirs)"
    hub.record = {**hub.record, "version": v + 1,     # the hub took theirs first…
                  "layouts": {"Main": json.dumps(theirs, indent=2)}}
    sent = len(hub.published[w])
    w._arr_actions.share()                            # …and drops this same-version one
    assert len(hub.published[w]) == sent + 1 and hub.record["version"] == v + 1
    assert "arrangement" not in json.loads(hub.record["layouts"]["Main"])
    hub._outbox.append(hub.record)
    hub.deliver()                                     # theirs replaces the file here
    data = _read(p.layout_path("Main"))
    assert data["layout"]["panels"][1]["title"] == "Temperature (theirs)"
    assert _same(data["arrangement"], L)              # …and the Share is back in it
    assert len(hub.published[w]) == sent + 2
    sent_key = json.loads(hub.record["layouts"]["Main"])["arrangement"]
    assert _same(sent_key, L) and hub.record["version"] == v + 2
    hub.put({"Main": theirs})                         # an older bench drops it again
    _pump(qapp, timeout=0.1)
    assert "arrangement" not in _read(p.layout_path("Main"))
    assert len(hub.published[w]) == sent + 2          # never twice


# -- Q-A1: a newer Share at the next open, Back to my arrangement -------------------

def test_a_newer_share_replaces_local_at_the_next_open_and_back_brings_it_back(
        qapp, make_window, tmp_path):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    _autosave(w)
    hub.put({"Main": _file(key=_key(K1, at=T2, by="LABOR-2"))})
    _switch_away_and_back(qapp, w)
    assert _same(_shown(w), K1)
    assert w.statusBar().currentMessage().endswith(
        "Opened “Main” with the arrangement LABOR-2 shared on 2 Nov 2026. Yours is "
        "kept: View ▸ Arrangement ▸ Back to my arrangement.")
    enabled, tip = _entries(w)["Back to my arrangement"]
    assert enabled and "a colleague's Share replaced it" in tip
    w.close()                                          # …also after a restart
    hub.benches.remove(w)
    _pump(qapp)
    w = _bench(qapp, make_window, tmp_path / "A", hub)
    assert _same(_shown(w), K1)
    assert w._arr_actions.restore_before() == (
        "Your arrangement of “Main” is back (this bench only).")
    assert _same(_shown(w), L) and _state(w) == "changed"
    store = w._arrangement_store()
    assert store.before("Main") is None
    assert store.local_base("Main") == A.signature(store.shared_info("Main")["tree"])
    _switch_away_and_back(qapp, w)                     # not replaced again
    assert _same(_shown(w), L)


# -- Reset and Undo reset (DESIGN §8.5.6) --------------------------------------------

def test_reset_and_undo_reset_across_a_restart(qapp, make_window, tmp_path):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    raw = open(p.layout_path("Main"), "rb").read()
    sent = len(hub.published[w])
    _gesture(w, L)
    assert w._arr_actions.reset() == (
        "Arrangement reset to the shared one (this bench only). View ▸ Arrangement ▸ "
        "Undo reset brings yours back.")
    assert _same(_shown(w), K0) and _state(w) == ""
    assert open(p.layout_path("Main"), "rb").read() == raw     # nothing shared changes
    assert len(hub.published[w]) == sent
    hub.benches.remove(w)
    w.close()
    _pump(qapp)
    w = _bench(qapp, make_window, tmp_path / "A", hub)
    assert _same(_shown(w), K0)
    entries = _entries(w)
    assert "Undo reset" in entries and entries["Undo reset"][0]
    assert w._arr_actions.restore_before().startswith("Reset undone")
    assert _same(_shown(w), L) and _state(w) == "changed"
    _autosave(w)
    assert _same(w._arrangement_store().local("Main"), L)
    assert open(p.layout_path("Main"), "rb").read() == raw


@pytest.mark.parametrize("action", ["reset", "undo"])
def test_reset_and_undo_with_edit_layout_on_leave_no_captured_local(
        qapp, make_window, tmp_path, action):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    w.edit_action.setChecked(True)
    w._arr_actions.reset()
    if action == "undo":
        w._arr_actions.restore_before()
    w.edit_action.setChecked(False)
    _pump(qapp, timeout=0.1)
    _autosave(w)
    store = w._arrangement_store()
    if action == "reset":
        assert store.local("Main") is None and _same(_shown(w), K0)
    else:
        assert _same(store.local("Main"), L) and _same(_shown(w), L)
    assert not w._arrangement_timer.isActive()


def test_a_gesture_drops_what_undo_would_bring_back_but_a_tab_click_does_not(
        qapp, make_window, tmp_path):
    """``before`` is kept until the next change of the arrangement (§8.5.4): a
    drag drops it; switching tabs changes no arrangement and keeps it."""
    from tests.test_arrangement_shared import _tab_click
    three = json.loads(json.dumps(LAYOUT))
    three["panels"].append({"id": "chart-3", "kind": "chart", "title": "Flow"})
    tabbed = _t({"split": "h", "sizes": [0.3, 0.7], "items": [
        {"panel": "chart-1"}, {"tabs": ["chart-2", "chart-3"], "current": "chart-3"}]})
    mine = _t({"split": "h", "sizes": [0.6, 0.4], "items": [
        {"panel": "chart-1"}, {"tabs": ["chart-2", "chart-3"], "current": "chart-3"}]})
    w, hub, p = _open(qapp, make_window, tmp_path, "hub",
                      {"Main": _file(three, key=_key(tabbed))})
    _gesture(w, mine)
    w._arr_actions.reset()
    w._arr_actions.refresh()
    _tab_click(qapp, w)
    assert w._arrangement_store().before("Main") is not None
    _drag(qapp, w)
    assert w._arrangement_store().before("Main") is None
    assert not _entries(w)["Back to my arrangement"][0]


# -- Save arrangement as new layout (Q-A2) ------------------------------------------

def test_save_arrangement_as_new_layout(qapp, make_window, tmp_path, monkeypatch):
    """A new file with the live content and this arrangement as its shared one (no
    devices, no window); the binding moves and the title names it; the original
    file's bytes stay; the original's ``local`` is cleared once the new file is
    written."""
    from ferrodac.core.layoutbase import bench_label
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    raw = open(p.layout_path("Main"), "rb").read()
    _gesture(w, L)
    commits = _commits(w, monkeypatch)
    sent = len(hub.published[w])
    seen = []

    def name(stem, default, shared):
        seen.append((stem, default, shared))
        return default
    w._arr_actions.ask_name = name
    text = w._arr_actions.save_as()
    from ferrodac.ui.arrangement_actions import stored_name
    new = stored_name(p, f"Main_{bench_label()}")
    assert seen == [("Main", new, True)]
    assert text == f"Now working in “{new}”. “Main” is unchanged for everyone."
    assert os.path.basename(w._active_layout_path) == f"{new}.json"
    assert w.windowTitle().startswith(f"ferroDAC — Shared — {new}")
    data = _read(p.layout_path(new))
    assert data["devices"] == [] and "geometry" not in data["dock"]
    assert safe_canonical(data["layout"]) == safe_canonical(w.dashboard.export_layout())
    assert _same(data["arrangement"], L)
    assert open(p.layout_path("Main"), "rb").read() == raw
    assert commits == [f"Layout: {new} (arrangement of Main)"]
    assert len(hub.published[w]) == sent + 1
    store = w._arrangement_store()
    assert store.local("Main") is None and store.local(new) is None
    assert _state(w) == ""
    w._open_layout(p.layout_path("Main"))           # the original: its shared one
    assert _same(_shown(w), K0) and w.windowTitle().startswith("ferroDAC — Shared — Main")


def test_save_as_refuses_an_existing_name_and_a_failed_write_changes_nothing(
        qapp, make_window, tmp_path, monkeypatch):
    from ferrodac.ui.arrangement_actions import Refused
    w, hub, p = _open(qapp, make_window, tmp_path, "hub",
                      {"Main": _file(key=_key(K0)), "Other": _file()})
    _gesture(w, L)
    _autosave(w)
    with pytest.raises(Refused, match="A layout named “Other” already exists"):
        w._arr_actions.save_as("Other", ask=False)

    def fail(path, working=False):
        raise PermissionError(13, "locked")
    monkeypatch.setattr(w, "_write_session", fail)
    with pytest.raises(Refused, match="could not be saved.*nothing changed"):
        w._arr_actions.save_as("Mine", ask=False)
    monkeypatch.undo()
    assert os.path.basename(w._active_layout_path) == "Main.json"
    assert _same(w._arrangement_store().local("Main"), L)
    assert not os.path.exists(p.layout_path("Mine"))


def test_the_save_as_dialog_names_the_layout_and_refuses_an_existing_name(qapp):
    from qtpy.QtWidgets import QDialogButtonBox

    from ferrodac.ui.arrangement_chip import SaveArrangementDialog
    dlg = SaveArrangementDialog("Main", "Main (LABOR-1)", lambda n: n == "Other")
    save = dlg.buttons.button(QDialogButtonBox.StandardButton.Save)
    assert dlg.info.text() == (
        "“Main (LABOR-1)” starts as a copy of “Main” with this arrangement. Everyone "
        "can open it; nobody's dashboard changes. This window switches to “Main "
        "(LABOR-1)”: panels and settings you change from now on go into it, not into "
        "“Main”.")
    assert save.isEnabled() and dlg.edit.toolTip() and save.toolTip()
    dlg.edit.setText("Other")
    assert not save.isEnabled() and "already exists" in dlg.warn.text()
    dlg.edit.setText("  ")
    assert not save.isEnabled()
    dlg.deleteLater()


# -- full screen, the first time, the title ------------------------------------------

def test_full_screen_shows_a_pill_and_the_first_change_says_once(
        qapp, make_window, tmp_path):
    from ferrodac.ui._common import app_settings
    from ferrodac.ui.arrangement_actions import FIRST_SAID
    app_settings().remove(FIRST_SAID)
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    w.statusBar().clearMessage()
    _drag(qapp, w, 60)
    assert w.statusBar().currentMessage() == (
        "Arrangement changed on this bench only. Share arrangement shows it to "
        "colleagues on ferroDAC 1.4.3 or newer at their next open.")
    w._arr_actions.reset()
    w.statusBar().clearMessage()
    w._set_fullscreen(True)
    _pump(qapp, timeout=0.2)
    _drag(qapp, w, 60)
    note = w._fs_note
    assert note is not None and note.isVisible()
    assert note.text() == "Arrangement changed here (this bench only)"
    assert w.statusBar().currentMessage() == ""        # said once on this machine
    assert w._fs_note_timer.interval() == 4000
    w._set_fullscreen(False)
    _pump(qapp, timeout=0.1)
    assert not note.isVisible() and w._arr_actions.chip.isVisibleTo(w)


def test_the_window_title_names_the_open_layout(qapp, make_window, tmp_path):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub",
                      {"Main": _file(key=_key(K0)), "Bake-out": _file()})
    assert w.windowTitle().startswith("ferroDAC — Shared — ")
    w._open_layout(p.layout_path("Bake-out"))
    assert w.windowTitle().startswith("ferroDAC — Shared — Bake-out")
    w._active_layout_path = None
    assert w.windowTitle() == "ferroDAC — Shared" or w.windowTitle().startswith(
        "ferroDAC — Shared  ·")


# -- the local API (DESIGN §8.5.6) ---------------------------------------------------

def test_the_four_api_verbs_with_their_reach(qapp, make_window, tmp_path):
    import types

    from ferrodac.core.control import ControlError, ScopeError
    from ferrodac.ui.appcontrol import build_control_surface
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    real_bridge = w._gui_bridge                      # (as tests/conftest's control_surface)
    w._gui_bridge = types.SimpleNamespace(post_and_wait=lambda fn, **kw: fn())
    surface = build_control_surface(w)
    w._gui_bridge = real_bridge
    verbs = {v["name"]: v for v in surface.describe()["verbs"]}
    assert verbs["layout.arrangement"]["kind"] == "query"
    assert verbs["layout.arrangement"]["scope"] == "read"
    assert ("Reaches every bench of the project on ferroDAC 1.4.3 or newer at its next "
            "open of the layout.") in verbs["layout.share_arrangement"]["description"]
    assert ("Adds a layout every bench sees; nobody's dashboard changes; this window "
            "switches to it.") in verbs["layout.save_arrangement_as"]["description"]
    assert "This bench only." in verbs["layout.reset_arrangement"]["description"]
    for name in ("layout.share_arrangement", "layout.save_arrangement_as",
                 "layout.reset_arrangement"):
        assert verbs[name]["scope"] == "control" and not verbs[name]["destructive"]
    got = surface.dispatch("layout.arrangement", scope="read")
    assert got["layout"] == "Main" and got["differs"] is False and got["state"] == ""
    assert _same(got["shared"], K0) and got["shared_by"] == "LABOR-1"
    with pytest.raises(ControlError, match="already shows the shared arrangement"):
        surface.dispatch("layout.reset_arrangement", scope="control")
    _gesture(w, L)
    got = surface.dispatch("layout.arrangement", scope="read")
    assert got["differs"] is True and got["state"] == "changed"
    assert _same(got["shown"], L)
    out = surface.dispatch("layout.share_arrangement", scope="control")
    assert out["ok"] and out["layout"] == "Main" and out["shared_at"]
    assert _same(_read(p.layout_path("Main"))["arrangement"], L)
    _gesture(w, K1)
    out = surface.dispatch("layout.reset_arrangement", scope="control")
    assert out["ok"] and _same(_shown(w), L)
    out = surface.dispatch("layout.save_arrangement_as", {"name": "Copy"},
                           scope="control")
    assert out == {"ok": True, "layout": "Copy",
                   "message": "Now working in “Copy”. “Main” is unchanged for everyone."}
    with pytest.raises(ControlError, match="already exists"):
        surface.dispatch("layout.save_arrangement_as", {"name": "Main"}, scope="control")
    with pytest.raises(ScopeError):
        surface.dispatch("layout.share_arrangement", scope="read")
    hub.put({"Copy": _file(key=_key(K1, at=A.format_stamp(time.time() + 3600),
                                    by="LABOR-2"))})
    _pump(qapp, timeout=0.1)
    _gesture(w, K0)
    with pytest.raises(ControlError, match="LABOR-2 shared a newer arrangement.*replace"):
        surface.dispatch("layout.share_arrangement", scope="control")
    surface.dispatch("layout.share_arrangement", {"replace": True}, scope="control")
    assert _same(_read(p.layout_path("Copy"))["arrangement"], K0)


# -- the menus and dialogs, clicked --------------------------------------------------

def test_the_view_menu_entries_run_their_action_and_say_the_result(
        qapp, make_window, tmp_path):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    w.arrangement_menu.aboutToShow.emit()
    {a.text(): a for a in w.arrangement_menu.actions()}[
        "Reset to the shared arrangement"].trigger()
    assert _same(_shown(w), K0)
    assert w.statusBar().currentMessage().startswith("Arrangement reset to the shared one")
    w.arrangement_menu.aboutToShow.emit()
    undo = {a.text(): a for a in w.arrangement_menu.actions()}["Undo reset"]
    assert undo.isEnabled()
    undo.trigger()
    assert _same(_shown(w), L)
    w.arrangement_menu.aboutToShow.emit()       # nothing left to bring back
    assert not {a.text(): a for a in w.arrangement_menu.actions()}[
        "Back to my arrangement"].isEnabled()


def test_the_share_question_offers_show_theirs_replace_cancel_in_that_order(
        qapp, make_window, tmp_path):
    from qtpy.QtCore import QTimer
    from qtpy.QtWidgets import QApplication, QMessageBox
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    acts = w._arr_actions
    box, show, replace = acts.question_box("Replace it?", True)
    box.show()
    _pump(qapp, timeout=0.1)
    cancel = box.button(QMessageBox.StandardButton.Cancel)
    assert show is not None and cancel is not None
    assert show.mapToGlobal(show.rect().topLeft()).x() < \
        replace.mapToGlobal(replace.rect().topLeft()).x() < \
        cancel.mapToGlobal(cancel.rect().topLeft()).x()
    assert show.toolTip() and replace.toolTip() and cancel.toolTip()
    box.hide()
    box.deleteLater()

    def click(text):
        def go():
            boxes = [b for b in QApplication.topLevelWidgets()
                     if isinstance(b, QMessageBox) and b.isVisible()]
            for b in boxes:
                for btn in b.buttons():
                    if btn.text().replace("&", "") == text:
                        btn.click()
        QTimer.singleShot(50, go)
    for text, want in (("Show theirs", "theirs"), ("Replace", "replace"),
                       ("Cancel", "cancel")):
        click(text)
        assert acts._ask_box("Replace it?", True) == want


def test_save_as_through_its_dialog_takes_the_default_name(
        qapp, make_window, tmp_path, monkeypatch):
    from ferrodac.core.layoutbase import bench_label
    from ferrodac.ui.arrangement_actions import stored_name
    from ferrodac.ui.arrangement_chip import SaveArrangementDialog
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    monkeypatch.setattr(SaveArrangementDialog, "exec",
                        lambda self: SaveArrangementDialog.DialogCode.Accepted)
    w._arr_actions.save_as()
    new = stored_name(p, f"Main_{bench_label()}")
    assert os.path.basename(w._active_layout_path) == f"{new}.json"
    monkeypatch.setattr(SaveArrangementDialog, "exec",
                        lambda self: SaveArrangementDialog.DialogCode.Rejected)
    assert w._arr_actions.save_as() == ""                 # cancelled: nothing
    assert os.path.basename(w._active_layout_path) == f"{new}.json"
    assert sorted(p.layouts()) == sorted(["Main", new])


def test_a_share_that_cannot_be_published_says_so_and_stays_in_the_file(
        qapp, make_window, tmp_path, monkeypatch):
    w, hub, p = _open(qapp, make_window, tmp_path, "hub", {"Main": _file(key=_key(K0))})
    _gesture(w, L)

    def locked(_p):
        raise PermissionError(13, "project.json locked")
    monkeypatch.setattr(w, "_republish_if_hub", locked)
    text = w._arr_actions.share()
    assert "could not be published" in text
    assert _same(_read(p.layout_path("Main"))["arrangement"], L)
    assert w._arr_actions._retry is None
