"""A save puts what was changed on this screen into the layout's file, and nothing else
(DESIGN §8.5.4). Real windows that share a hub project, in one process
(tests/harness/two_windows.py). The merge itself, without a window: test_layoutsave.py.

"A" and "B" are two PCs. "B is behind" means that its file already has A's change and its
screen does not show it: that is what every open screen is like until the layout is opened again.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

import ferrodac.ui.app as app
from ferrodac.core import arrangement as arr
from ferrodac.core import layoutsave
from ferrodac.core.layoutbase import BASE_KEY, safe_canonical
from ferrodac.core.projects import json_bytes, layout_lock, put_file, put_layout
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.core.sharedstate import CONFLICTS
from tests.harness.two_windows import PID, Bench, Hub, chart, layout_doc, meet, pump

FIXTURES = sorted((Path(__file__).parent / "data/sharedstate/layouts").glob("*.json"))


@pytest.fixture
def benches(qapp, make_window, tmp_path, monkeypatch):
    """``benches(n, layouts)`` → (hub, A, B…): all have the project open, and are in step."""
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.02, 0.05))
    made = []

    def make(n=2, layouts=None, **kw):
        hub = Hub(layouts or {"Main": layout_doc([chart(i) for i in range(1, 5)])})
        made.extend(Bench(qapp, make_window, hub, "AB"[i], tmp_path / "AB"[i], **kw)
                    for i in range(n))
        meet(*made)
        return hub, *made
    yield make
    for b in made:                              # (the window itself: make_window's)
        b.disconnect()
        b.w._autosave_timer.stop()
        b.w._autosave_on = False


@pytest.fixture
def full(monkeypatch):
    """``full(True)``: a layout file cannot be written (``full("Main")``: that one)."""
    state = {"what": False}
    for module, name in ((layoutsave, "put_file"), (app, "put_layout")):
        real = getattr(module, name)

        def put(path, raw, real=real):
            if state["what"] is True and "layouts" in path or \
                    isinstance(state["what"], str) and path.endswith(f"{state['what']}.json"):
                raise PermissionError(13, "held open", path)
            return real(path, raw)
        monkeypatch.setattr(module, name, put)
    return lambda what: state.update(what=what)


def untouched(hub, *benches):
    """A function that says whether since now nobody wrote a layout file or sent a record."""
    def state():
        return hub.taken, [(f, Path(b.path(f)).stat().st_mtime_ns, b.raw(f))
                           for b in benches for f in b.project.layouts()]
    before = state()
    return lambda: state() == before


# -- without an edit ------------------------------------------------------------------------

def test_nothing_is_written_without_an_edit(benches):
    """However often the layout is saved, opened and started, and whatever arrives."""
    hub, a, b = benches()
    same = untouched(hub, a, b)
    for _ in range(2):
        b.save()
        b.reopen()
    b.restart()
    b.save()
    assert same()
    a.title("chart-1", "A1")
    meet(a, b)
    same = untouched(hub, a, b)
    b.save()                                   # behind
    assert b.shown()["chart-1"] == "t1" and b.filed()["chart-1"] == "A1"
    b.reopen()
    b.restart()
    b.save()
    assert same() and b.shown()["chart-1"] == "A1" and not b.kept_aside()


@pytest.mark.parametrize("instruments", [False, True], ids=["bare", "instruments"])
def test_a_layout_of_another_version_is_only_looked_at(benches, qapp, instruments):
    """Layouts that 1.4.0 to 1.4.6 have written, with every kind of panel in them, with the
    instruments connected and without: opening one exports something else than the file has
    (an older version's keys are missing or others are there), and that is no edit."""
    from ferrodac.ui.panels import PANEL_TYPES
    kinds = [{"id": f"{k}-{i}", "kind": k, "title": k, "state": {}}
             for i, k in enumerate(PANEL_TYPES, 1)]
    files = [f for f in FIXTURES if not instruments or f.stem == "1.4.0-opened-1.4.3"]
    assert len(kinds) >= 14 and len(files) == (1 if instruments else 14)
    hub, b = benches(1, {"All kinds": layout_doc(kinds), **{
        f.stem: json.loads(f.read_text(encoding="utf-8")) for f in files}})
    if instruments:
        from tests.harness.sharedstate_fixtures import DEVICES
        b.w.manager.request_devices(DEVICES)
        assert pump(qapp, cond=lambda: len(b.d._sources) > 5)
    same = untouched(hub, b)
    for name in b.project.layouts():
        b.w._open_layout(b.path(name))
        b.save()
        b.d._emit_ports()                      # a device's channels come again
        b.save()
        assert same(), name
    b.restart()
    b.save()
    assert same()


def test_who_works_alone_is_not_told_of_others(benches):
    """A layout with groups, whose panels the import puts last in its list."""
    hub, b = benches(1, {"Main": json.loads(next(
        f for f in FIXTURES if f.stem == "1.4.6-base").read_text(encoding="utf-8"))})
    assert list(b.shown()) != list(b.filed())
    b.title("chart-1", "B1", save=False)
    b.d.add_panel("numeric", title="new")
    b.save()
    assert safe_canonical(b.doc()["layout"]) == safe_canonical(b.d.export_layout())
    b.stop()
    told = len(b.told)
    b.start()
    b.save()
    assert b.shown()["chart-1"] == "B1"
    assert not [m for m in b.told[told:] if "another bench" in m]


# -- one edits, the other is behind ----------------------------------------------------------

def test_both_edit_and_the_file_has_both(benches):
    hub, a, b = benches()
    a.title("chart-1", "A1")
    a.d.add_panel("numeric", title="A's")
    a.save()
    meet(a, b)
    told = len(b.told)
    b.title("chart-2", "B2")
    for i in range(3):                         # the saves after the first one know it, too
        b.title("chart-3", f"B3 {i}")
    meet(a, b)
    both = {"chart-1": "A1", "chart-2": "B2", "chart-3": "B3 2", "chart-4": "t4",
            "numeric-1": "A's"}
    assert sorted(b.filed().values()) == sorted(both.values()) and a.filed() == b.filed()
    assert not a.asked() and not b.asked()
    assert b.shown()["chart-1"] == "t1" and "A's" not in b.shown().values()   # left alone
    assert not [t for t in b.told[told:] if "layout" in t.lower()]
    b.restart()
    assert sorted(b.shown().values()) == sorted(both.values()) and not b.kept_aside()
    a.reopen()
    assert sorted(a.shown().values()) == sorted(both.values())


def test_the_same_value_is_asked_once_and_answered_by_who_has_seen_it(benches):
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    b.told.clear()
    for text in ("B1", "B2", "B3"):            # behind: one question, and told once
        b.title("chart-1", text)
        assert b.asked() == {"[chart-1]/title": ["A1", text]} and b.filed()["chart-1"] == text
    said = [t for t in b.told if "others had changed the same" in t]
    assert len(said) == 1 and "t1" in said[0] and "“Main”" in said[0], b.told
    meet(a, b)
    assert a.asked() == b.asked()
    b.title("chart-2", "B2")                   # another edit answers nothing
    assert b.asked()
    a.title("chart-3", "A3")
    meet(a, b)
    pump(b.qapp, 0.3)                          # (the lane says its news together)
    assert b.asked() and a.asked()
    assert not [t for t in b.told if "a colleague's" in t], "B knows it from the save"
    a.reopen()
    assert a.shown()["chart-1"] == "B3"
    a.title("chart-1", "A9")                   # A has seen it
    meet(a, b)
    assert not a.asked() and not b.asked() and b.filed()["chart-1"] == "A9"
    b.title("chart-4", "B4")                   # B shows the old value of a decided question
    assert not b.asked() and b.filed()["chart-1"] == "A9"
    b.title("chart-1", "B5")                   # and now changes it, without having seen A9
    assert b.asked() == {"[chart-1]/title": ["A9", "B5"]}


@pytest.mark.parametrize("how", ["opened again", "started again"])
def test_whose_own_value_counts_answers_after_an_open(benches, how):
    """B's value counts, so B's screen equals the file: it is opened from this machine's own
    session and not from the file. B knows the question all the same."""
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    b.title("chart-1", "B1")
    assert b.asked()
    b.reopen() if how == "opened again" else b.restart()
    b.title("chart-1", "B2")
    assert not b.asked() and b.filed()["chart-1"] == "B2"


def test_the_open_layout_is_opened_again_in_the_navigator(benches, qapp):
    """What every message about a question says to do."""
    from qtpy.QtCore import Qt
    hub, a, b = benches(2, {"Main": layout_doc([chart(1), chart(2)]), "Two": layout_doc([chart(3)])})
    a.title("chart-1", "A1")
    a.title("chart-2", "A2")
    meet(a, b)
    b.title("chart-1", "B1")
    nav = b.w.navigator
    rows = {i.data(0, Qt.UserRole)["path"]: i for i in nav._tree.findItems(
        "", Qt.MatchContains | Qt.MatchRecursive) if i.data(0, Qt.UserRole).get("t") == "layout"}
    assert [nav._actions_for(rows[b.path(n)].data(0, Qt.UserRole))[0][0] for n in ("Main", "Two")] \
        == ["↗ Open again", "↗ Open"]
    nav._on_double_clicked(rows[b.path()])
    assert pump(qapp, cond=lambda: b.shown()["chart-2"] == "A2", timeout=5)
    b.title("chart-1", "B2")
    assert not b.asked() and b.filed() == {"chart-1": "B2", "chart-2": "A2"}


@pytest.mark.parametrize("new", ["", "edit", "question", "arrangement", "order"])
def test_opening_it_again_builds_nothing_anew_when_nothing_is_new(benches, new):
    """The open layout was double-clicked by mistake, in the middle of a measurement."""
    doc = layout_doc([chart(1), chart(2)], routes={"u/a": ["chart-1"], "u/b": ["chart-1"]})
    doc["panel_order"] = {"chart-1": ["u/a", "u/b"]}
    hub, a, b = benches(2, {"Main": doc})
    a.title("chart-2", "A")                    # (now the file is as this version writes it)
    meet(a, b)
    b.reopen()
    if new == "edit":
        a.title("chart-1", "A1")
    elif new == "question":
        b.title("chart-2", "B", save=False)
        a.title("chart-2", "A again")
        a.deliver(), b.deliver()
        b.save()
        assert b.shown() == b.filed() and b.asked()
    elif new == "arrangement":
        rows = a.w._arranger.panel_rows()
        a.w._arranger.apply(arr.fit(None, rows[::-1]))
        a.w._arr_actions.share(ask=False)
        a.idle()
    elif new == "order":
        a.d._orders["chart-1"] = ["u/b", "u/a"]
        a.d._order_known.add("chart-1")
        a.title("chart-2", "the same")         # (an order goes along with the next edit)
        meet(a, b)
        b.title("chart-2", "the same")
        assert b.shown() == b.filed() and not b.asked()
    meet(a, b)
    was, item = b.d.panel("chart-1"), {"t": "layout", "path": b.path(), "active": True}
    b.w.navigator._open_item(item)
    assert (b.d.panel("chart-1") is not was) == bool(new)
    if not new:
        assert "shows all that is in it" in b.told[-1]
        b.title("chart-1", "B1", save=False)   # an edit that is not saved yet is no news either
        b.w.navigator._open_item(item)
        assert b.d.panel("chart-1") is was and b.shown()["chart-1"] == "B1"
        b.save()
    b.w.navigator._open_item(item)             # and the second time there is nothing new
    was = b.d.panel("chart-1")
    b.w.navigator._open_item(item)
    assert b.d.panel("chart-1") is was


def test_a_question_is_still_said_after_what_the_same_action_says(benches, monkeypatch):
    """The save belongs to an action that has lines of its own for the status bar, and a commit
    that has another one. The question comes back when they are gone."""
    hub, a, b = benches()
    for n in (1, 2, 3):
        a.title(f"chart-{n}", f"A{n}")
    meet(a, b)
    monkeypatch.setattr(app.QInputDialog, "getText", lambda *a, **k: ("Main", True))
    monkeypatch.setattr(app.QMessageBox, "question", lambda *a: app.QMessageBox.Yes)
    other = next(q.id for q in b.w._project_mgr.projects() if q.id != PID)
    bar = b.w.statusBar()
    for n, act in enumerate((lambda: b.w._arr_actions.share(ask=False), b.w._on_add_layout,
                             lambda: b.w._switch_project(other)), 1):
        b.title(f"chart-{n}", f"B{n}", save=False)
        b.w._schedule_autosave()
        act()
        b.idle()
        said = f'others had changed the same: Chart "t{n}"'
        assert len(b.asked()) == n and said not in bar.currentMessage()
        bar.clearMessage()                     # (the time of that line is over)
        assert said in bar.currentMessage() and said in bar.toolTip()
        bar.showMessage("Something else", 1000)
        bar.clearMessage()
        assert said in bar.currentMessage()
        b.w._question_line._since -= app.QUESTION_MS / 1000
        bar.clearMessage()                     # it was there for its time
        assert not bar.currentMessage()


def test_a_question_that_comes_just_after_the_start_is_known(benches):
    """The app shows this PC's session, and a moment later the first record has a question about
    it. What is on screen counts, so there is nothing to show anew."""
    hub, b = benches(1)
    b.disconnect()
    b.title("chart-1", "B1")
    hub.colleague(lambda doc: doc["layout"]["panels"][0].update(title="A1"))
    b.restart()
    assert b.filed()["chart-1"] == b.shown()["chart-1"] == "B1"
    assert b.asked() == {"[chart-1]/title": ["A1", "B1"]}
    b.title("chart-2", "B2")
    assert b.asked()
    b.title("chart-1", "B3")
    assert not b.asked() and b.filed()["chart-1"] == "B3"


def test_an_answer_over_a_detour(benches):
    """B opens the question, types something else and then the value that counted before."""
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    b.title("chart-1", "B1")
    b.reopen()
    b.title("chart-1", "zz")
    b.title("chart-1", "B1")
    assert not b.asked() and b.filed()["chart-1"] == "B1"


def test_a_question_that_came_while_the_layout_was_opened_is_not_known(benches, monkeypatch):
    """The questions a screen knows are those of the bytes it was built from."""
    hub, a, b = benches()
    b.title("chart-2", "B2")
    b.w._switch_project(next(q.id for q in b.w._project_mgr.projects() if q.id != PID))
    real = type(b.d).import_layout

    def slow(self, *args, **kw):
        out = real(self, *args, **kw)
        monkeypatch.undo()
        doc = b.doc()
        doc[CONFLICTS] = [{
            "field": "layout/panels[chart-1]/title", "label": "“t1” > title", "base": "t0",
            "in_force": "t1", "values": [
                {"value": v, "by": "", "bench": "X", "at": f"2026-12-31T10:00:0{i}Z",
                 "commit": "v1"} for i, v in enumerate(("t1", "x1"))]}]
        put_file(b.path(), json_bytes(doc))
        return out
    monkeypatch.setattr(type(b.d), "import_layout", slow)
    b.w._switch_project(PID)
    assert b.asked()
    b.title("chart-1", "B1")
    assert b.asked()


def test_deleted_there_edited_here(benches):
    hub, a, b = benches()
    a.delete("chart-2")
    meet(a, b)
    b.title("chart-1", "B1")
    assert "chart-2" not in b.filed() and not b.asked()
    b.title("chart-2", "B2")                   # now it is wanted
    meet(a, b)
    assert a.filed()["chart-2"] == "B2" and a.asked() == {"[chart-2]": ["deleted", "kept"]}
    a.reopen()
    a.delete("chart-2")
    meet(a, b)
    b.title("chart-3", "B3")
    assert "chart-2" not in b.filed() and not b.asked()


def test_deleted_here_edited_there(benches):
    hub, a, b = benches()
    a.title("chart-2", "A2")
    meet(a, b)
    b.delete("chart-2")                        # B has not seen A2: kept, and asked
    assert b.filed()["chart-2"] == "A2" and b.asked() == {"[chart-2]": ["deleted", "kept"]}
    b.title("chart-1", "B1")
    assert b.asked()
    b.reopen()
    assert b.shown()["chart-2"] == "A2"
    b.delete("chart-2")
    meet(a, b)
    assert "chart-2" not in a.filed() and not a.asked()


def test_an_edit_that_is_taken_back_is_an_edit(benches):
    """A limit on purpose (DESIGN §8.2, What stays open): B's t1 is typed later than A1."""
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    b.title("chart-1", "B1")
    b.title("chart-1", "t1")
    assert b.filed()["chart-1"] == "t1" and b.asked() == {"[chart-1]/title": ["A1", "t1"]}


def test_what_is_beside_the_layout_stays(benches):
    """A later version's key, and a cursor of before 0.39, which is kept elsewhere since."""
    doc = layout_doc([chart(1), chart(2)])
    doc["layout"].pop("processors")
    doc["layout"]["cursors"] = [{"id": "cur1", "source": "u/spec", "mz": 28, "name": "N2"}]
    doc["later"] = {"x": [1]}
    hub, b = benches(1, {"Main": doc})
    b.title("chart-2", "B2")
    now = b.doc()
    assert now["later"] == doc["later"] and "cursors" not in now["layout"] and not b.asked()
    cursor, = b.d._processors.values()
    cursor.name = "CO"
    b.d._emit_ports()
    b.save()
    b.reopen()
    assert [p.name for p in b.d._processors.values()] == ["CO"]


def test_an_order_of_channels_that_a_colleague_has_changed(benches):
    """It is no part of the layout, and was written from this screen with every save."""
    def order(bench, *keys):
        bench.d._orders["chart-1"] = list(keys)
        bench.d._order_known.add("chart-1")
    doc = layout_doc([chart(1), chart(2)], routes={k: ["chart-1"] for k in ("u/a", "u/b", "u/c")})
    doc["panel_order"] = {"chart-1": ["u/a", "u/b", "u/c"]}
    hub, a, b = benches(2, {"Main": doc})
    order(a, "u/c", "u/a", "u/b")
    a.title("chart-2", "A2")                   # (an order goes along with the next edit)
    meet(a, b)
    for text in ("B1", "B1 again"):
        b.title("chart-1", text)
        assert b.doc()["panel_order"] == {"chart-1": ["u/c", "u/a", "u/b"]}
    b.restart()
    b.reopen()
    assert b.d.export_panel_order() == {"chart-1": ["u/c", "u/a", "u/b"]}
    order(b, "u/b", "u/c", "u/a")              # and now B makes one
    b.title("chart-1", "B2")
    meet(a, b)
    assert a.doc()["panel_order"] == {"chart-1": ["u/b", "u/c", "u/a"]}
    a.reopen()
    assert a.d.export_panel_order() == {"chart-1": ["u/b", "u/c", "u/a"]}


def test_two_dimensions_in_one_chart_ask_nothing(benches, qapp):
    """A chart shows one unit. One that an older version has given two is opened with a second
    chart for the other one, on every PC by itself: the same chart, so nobody is asked about it."""
    from tests.harness.sharedstate_fixtures import DEVICES
    hub, a, b = benches()
    for x in (a, b):
        x.w.manager.request_devices(DEVICES)
        assert pump(qapp, cond=lambda x=x: len(x.d._sources) > 5)
    units = {}
    for key, port in a.d._sources.items():
        if port.dtype == "float" and key in b.d._sources:
            units.setdefault(port.unit, key)
    (_u1, first), (unit, second) = list(units.items())[:2]
    hub.colleague(lambda d: d["layout"].update(routes={first: ["chart-1"], second: ["chart-1"]}))
    a.d.add_panel("chart", title="Mine")       # (one more here: "Chart 6" there, 7 here)
    a.d._emit_ports()
    a.save()
    meet(a, b)
    for x in (a, b):
        x.reopen()
        assert pump(qapp, cond=lambda x=x: len(x.d._panels) == len(x.filed()) + 1
                    or f"t1 ({unit})" in x.filed().values(), timeout=5)
        x.save()
    meet(a, b)
    assert f"t1 ({unit})" in a.filed().values() and len(a.filed()) == 6
    assert a.filed() == b.filed() and not a.asked() and not b.asked()


def test_a_slider_is_part_of_the_layout(benches):
    """Its position is saved with it. A save without a move leaves a colleague's; of two that
    have moved it the later one counts, and nobody is asked (DESIGN §8.6.4)."""
    slider = {"id": "slider-2", "kind": "slider", "title": "Valve", "state": {
        "pos": 0, "min": 0.0, "max": 10.0, "step": 0.5, "unit": "V"}}
    hub, a, b = benches(2, {"Main": layout_doc([chart(1), slider])})
    a.d.panel("slider-2")._slider.setValue(5)
    a.save()
    meet(a, b)
    b.title("chart-1", "B1")
    assert b.doc()["layout"]["panels"][1]["state"]["pos"] == 5 and not b.asked()
    b.d.panel("slider-2")._slider.setValue(9)
    b.save()
    assert b.doc()["layout"]["panels"][1]["state"]["pos"] == 9 and not b.asked()


# -- a new id --------------------------------------------------------------------------------

def two_new_ones(hub, b, panel=chart, marks=()):
    """X and Y, two 1.4.x, have each added a panel number 5. X's came first, and B shows it. When
    Y's comes, in a record that was made without X's, one of the two gets another id."""
    base = json.loads(hub.record["layouts"]["Main"])
    b.disconnect()
    doc = b.doc()
    doc["layout"]["panels"].append(panel(5, "X's"))
    if marks:
        doc[CONFLICTS] = [*marks]
    put_layout(b.path(), json_bytes(doc))
    b.w._project_sync.synced.emit(PID, ["layouts/Main.json"])
    b.idle()
    b.reopen()
    base["layout"]["panels"].append(panel(5, "Y's"))
    b.title("chart-1", "B1")
    hub.record = {**hub.record, "version": b.project.version + 1,
                  "layouts": {"Main": json.dumps(base, indent=2)}}
    b.connect()
    b.idle()
    meet(b)
    titles = b.filed()
    assert sorted(titles.values()) == ["B1", "X's", "Y's", "t2", "t3", "t4"], titles
    return next(i for i, t in titles.items() if t == "X's"), \
        next(i for i, t in titles.items() if t == "Y's")


def test_an_edit_finds_its_panel_under_another_id(benches):
    hub, b = benches(1)
    x, y = two_new_ones(hub, b)
    for text in ("one", "two"):
        b.title("chart-5", text)
        assert b.filed()[x] == text and b.filed()[y] == "Y's" and not b.asked()
    b.d._routes.setdefault("u/x", set()).add("chart-5")
    b.d._emit_ports()
    b.save()
    assert b.doc()["layout"]["routes"] == {"u/x": [x]}
    b.delete("chart-5")
    assert x not in b.filed() and b.filed()[y] == "Y's" and not b.asked()


def test_a_question_is_answered_under_another_id(benches):
    hub, b = benches(1)
    x, y = two_new_ones(hub, b, marks=[{
        "field": "layout/panels[chart-5]/title", "label": "“X's” > title", "base": "X0",
        "in_force": "X's", "values": [
            {"value": v, "by": "", "bench": "X", "at": f"2026-12-31T10:00:0{i}Z", "commit": "v1"}
            for i, v in enumerate(("X1", "X's"))]}])
    assert b.asked() == {f"[{x}]/title": ["X's", "X1"]}
    b.title("chart-5", "decided")
    assert not b.asked() and b.filed()[x] == "decided" and b.filed()[y] == "Y's"


def test_a_panel_that_both_have_changed_under_another_id_is_the_limit(benches):
    """Somebody has changed X's chart since it got its new id, and B, who shows it as chart-5,
    has as well: nothing says any more that the two are the same. B's next edit of it lands on
    the chart that is chart-5 now. It is asked about, so somebody sees it (DESIGN §8.2)."""
    hub, b = benches(1)
    x, y = two_new_ones(hub, b)
    assert y == "chart-5"
    doc = b.doc()
    next(p for p in doc["layout"]["panels"] if p["id"] == x)["title"] = "X's, later"
    put_layout(b.path(), json_bytes(doc))
    b.d._routes.setdefault("u/x", set()).add("chart-5")
    b.d._emit_ports()
    b.save()
    assert b.doc()["layout"]["routes"] == {"u/x": [x]} and not b.asked()
    b.title("chart-5", "B's")
    assert b.filed()[y] == "B's" and b.filed()[x] == "X's, later"
    assert b.asked() == {"[chart-5]/title": ["B's", "Y's"]}


def test_a_control_under_another_id_is_told(benches):
    """Its channel has another name now. The screen goes on under the old one, and the user is
    told once what to do."""
    def slider(n, title):
        return {"id": f"slider-{n}", "kind": "slider", "title": title, "state": {
            "pos": 3, "min": 0.0, "max": 10.0, "step": 0.5, "unit": "V"}}
    hub, b = benches(1)
    b.told.clear()
    x, _y = two_new_ones(hub, b, slider)
    assert [k for k in b.d._sources if k.startswith("ui/")] == ["ui/slider-5"]
    said = [t for t in b.told if "Until the layout is opened again" in t]
    assert len(said) == 1 and f"slider-5 is {x}" in said[0], b.told
    b.reopen()
    assert f"ui/{x}" in b.d._sources


# -- writes that fail, and a PC that dies -----------------------------------------------------

def test_an_edit_that_could_not_be_written_goes_in_later_and_once(benches, full):
    hub, a, b = benches()
    a.title("chart-2", "A2")
    meet(a, b)
    full(True)
    b.title("chart-1", "B1")
    b.title("chart-1", "B1 again")
    assert b.told[-1].startswith("Layout NOT autosaved") and b.filed()["chart-1"] == "t1"
    assert b.working()[BASE_KEY]["screen"]["panels"][0]["title"] == "t1"   # the base
    b.restart(killed=True)                     # still held: the edit stays on the screen
    assert b.shown()["chart-1"] == "B1 again" and "NOT autosaved" in b.told[-1]
    full(False)
    b.stop(killed=True)
    b.start()
    b.save()
    meet(a, b)
    assert b.shown()["chart-1"] == "B1 again" == a.filed()["chart-1"]
    assert b.shown()["chart-2"] == "A2" and not a.asked() and not b.kept_aside()
    assert [t for t in b.told if "a change made here was not in the shared layout" in t]
    a.reopen()
    a.title("chart-1", "A9")                   # A has the last word: it is not merged again
    meet(a, b)
    b.restart(killed=True)
    b.save()
    meet(a, b)
    assert b.shown()["chart-1"] == "A9" == a.filed()["chart-1"] and not a.asked()


def test_killed_between_the_file_and_the_working_session(benches, monkeypatch):
    hub, a, b = benches()
    b.title("chart-1", "B1", save=False)
    monkeypatch.setattr(b.w, "_put_working", lambda *a: (_ for _ in ()).throw(OSError("killed")))
    b.save()
    b.deliver()
    b.stop(killed=True)
    a.title("chart-2", "A2")
    meet(a)
    assert a.filed()["chart-1"] == "B1"
    a.reopen()
    a.title("chart-1", "A1")
    b.start()
    b.save()
    meet(a, b)
    assert b.shown() == {"chart-1": "A1", "chart-2": "A2", "chart-3": "t3", "chart-4": "t4"}
    assert a.filed() == b.filed() == b.shown() and not a.asked()


def test_killed_before_the_record_hears_of_it(benches, monkeypatch):
    hub, a, b = benches()
    monkeypatch.setattr(b.w, "_republish_active_if_hub",
                        lambda: (_ for _ in ()).throw(RuntimeError("killed")))
    b.title("chart-1", "B1")
    b.stop(killed=True)
    b.start()
    b.idle()
    assert pump(b.qapp, cond=lambda: bool(a.queue), timeout=5)
    meet(a, b)
    assert a.filed()["chart-1"] == "B1"


def test_killed_while_a_late_edit_is_shown(benches, full, monkeypatch):
    """The edit is in the file, and the PC dies before the layout is on the screen. By the next
    start A has decided otherwise, having seen the edit: it does not go in a second time."""
    hub, a, b = benches()
    a.title("chart-2", "A2")
    full(True)
    b.title("chart-1", "B old")
    full(False)
    meet(a, b)
    b.stop(killed=True)
    shown = app.MainWindow._open_session_data
    saved = []

    def dies(self, *args, **kw):
        if str(self._app_dir()) == b.dir and not saved:
            saved.append(Path(b.dir, "hub_cache", PID, "working.json").read_bytes())
        return shown(self, *args, **kw)
    monkeypatch.setattr(app.MainWindow, "_open_session_data", dies)
    b.start()
    b.w._republish_active_if_hub()
    b.idle()
    meet(a, b)
    assert a.filed()["chart-1"] == "B old"
    a.reopen()
    a.title("chart-1", "A new")
    meet(a, b)
    b.stop(killed=True)
    Path(b.dir, "hub_cache", PID, "working.json").write_bytes(saved[0])
    b.start()
    b.save()
    meet(a, b)
    assert a.filed()["chart-1"] == "A new" == b.shown()["chart-1"] and not a.asked()


def test_an_edit_that_goes_in_at_the_start_reaches_the_others(benches, full):
    """Also in a project without a repository, where nobody looks for an edit that was not sent.
    And when it meets a colleague's, the line that says so fits into the status bar."""
    hub, a, b = benches(2, clone=False)
    full(True)
    b.title("chart-1", "B late")
    full(False)
    b.stop(killed=True)
    a.title("chart-1", "A1")
    b.told.clear()
    b.start()
    b.save()
    meet(a, b)
    assert a.filed()["chart-1"] == "B late" == b.shown()["chart-1"]
    said, = [t for t in b.told if "others had changed the same" in t]
    assert said.startswith("A change made here is saved only now. In layout “Main”")
    assert len("Project “Shared” — " + said) < 268


def test_a_damaged_layout_file_was_deleted_by_nobody(benches):
    hub, b = benches(1)
    Path(b.path()).write_text("{ half", encoding="utf-8")
    b.title("chart-1", "B1")
    assert b.filed()["chart-1"] == "B1" and not b.asked()
    assert [f for f in os.listdir(os.path.dirname(b.path())) if "restore-failed" in f]


def test_an_edit_that_1_4_6_could_not_save(benches, full):
    """Its note has no base. The file is as it was then, so the file is the base."""
    hub, a, b = benches()
    full(True)
    b.title("chart-1", "typed in 1.4.6")
    full(False)
    b.stop(killed=True)
    path = Path(b.dir, "hub_cache", PID, "working.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("screen", "marks", "file", "merges"):
        data[BASE_KEY].pop(key, None)
    path.write_text(json.dumps(data), encoding="utf-8")
    b.start()
    b.save()
    meet(a, b)
    assert a.filed()["chart-1"] == "typed in 1.4.6" == b.shown()["chart-1"]


def test_the_file_is_changed_while_it_is_merged(benches, monkeypatch):
    """A worker that holds the project's lock replaces the file after the save has read it: the
    save, which waits for no lock, begins again. When that goes on and on, nothing is written,
    the user is not bothered, and the next autosave puts the edit in."""
    hub, a, b = benches()
    real, left = layoutsave.merged, [1]

    def busy(path, doc, *args):
        if left[0]:
            left[0] -= 1
            now = b.doc()
            now["layout"]["panels"][0]["title"] = f"worker {left[0]}"
            put_file(path, json_bytes(now))
        return real(path, doc, *args)
    monkeypatch.setattr(layoutsave, "merged", busy)
    b.title("chart-2", "B2")
    assert b.filed()["chart-1"] == "worker 0" and b.filed()["chart-2"] == "B2"
    left[0] = layoutsave.TRIES
    b.told.clear()
    b.w._autosave_timer.stop()
    b.title("chart-3", "B3", save=False)
    b.w._do_autosave()
    assert b.w._autosave_timer.isActive()      # again, soon
    assert b.filed()["chart-3"] == "t3" and not any("NOT" in t for t in b.told)
    b.save()
    assert b.filed()["chart-3"] == "B3" and b.filed()["chart-1"] == "worker 0"
    left[0] = 2 * layoutsave.TRIES
    b.title("chart-4", "B4", save=False)
    b.save()
    b.save()                                   # the second time in a row it is said
    assert "NOT autosaved" in b.told[-1]
    b.save()
    assert b.filed()["chart-4"] == "B4"


def test_the_window_does_not_wait_for_the_lock(benches):
    hub, b = benches(1)
    holds, done = threading.Event(), threading.Event()

    def worker():
        with layout_lock(b.path()).hold("putting a hub record into the project"):
            holds.set()
            done.wait(10)
    t = threading.Thread(target=worker)
    t.start()
    assert holds.wait(5)
    try:
        began = time.perf_counter()
        b.title("chart-1", "B1", save=False)
        b.w._do_autosave()
        took = time.perf_counter() - began
    finally:
        done.set()
        t.join()
    assert b.filed()["chart-1"] == "B1" and took < 2


# -- the base moves with the layout ------------------------------------------------------------

def test_a_change_that_an_older_version_puts_back_is_kept(benches):
    """1.4.0 publishes what its screen shows, also when somebody else's change is not on it.
    Nobody can tell that from an edit, so it counts. B's own version is kept beside the
    project when the layout is opened again, also after another save."""
    hub, b = benches(1)
    stale = hub.record["layouts"]
    b.title("chart-1", "B1")
    b.title("chart-2", "B2")
    meet(b)
    hub.publish({**hub.record, "version": hub.record["version"] + 1, "layouts": stale})
    meet(b)
    assert b.filed()["chart-1"] == "t1"
    b.title("chart-3", "B3")
    b.reopen()
    assert b.shown() == {"chart-1": "t1", "chart-2": "t2", "chart-3": "B3", "chart-4": "t4"}
    kept, = b.kept_aside()
    assert "B1" in Path(kept).read_text(encoding="utf-8") and os.path.basename(kept) in b.told[-1]
    b.title("chart-4", "B4")
    meet(b)
    b.reopen()
    assert len(b.kept_aside()) == 1


def test_a_change_is_put_back_while_another_project_is_open(benches):
    """Nothing of the layout is on the screen then. The copy is made all the same, when the
    project is opened again, also after a start."""
    hub, b = benches(1)
    stale = hub.record["layouts"]
    b.title("chart-1", "B1")
    meet(b)
    b.w._switch_project(next(q.id for q in b.w._project_mgr.projects() if q.id != PID))
    hub.publish({**hub.record, "version": hub.record["version"] + 1, "layouts": stale})
    meet(b)
    b.restart()
    b.idle()
    assert b.w._project_mgr.active.id != PID and b.filed()["chart-1"] == "t1"
    b.w._switch_project(PID)
    kept, = b.kept_aside()
    assert b.shown()["chart-1"] == "t1" and "B1" in Path(kept).read_text(encoding="utf-8")
    assert os.path.basename(kept) in b.told[-1]
    b.save()
    b.reopen()
    assert len(b.kept_aside()) == 1


def test_another_layout_and_back(benches):
    hub, a, b = benches(2, {"Main": layout_doc([chart(1), chart(2)]),
                            "Other": layout_doc([chart(1, "o1"), chart(3, "o3")])})
    a.w._open_layout(a.path("Other"))
    a.title("chart-1", "A, other")
    meet(a, b)
    b.w._open_layout(b.path("Other"))
    b.title("chart-3", "B, other")
    b.w._open_layout(b.path("Main"))
    b.title("chart-2", "B2")
    meet(a, b)
    assert a.filed("Other") == {"chart-1": "A, other", "chart-3": "B, other"}
    assert a.filed("Main") == {"chart-1": "t1", "chart-2": "B2"}
    assert not a.asked("Other") and not a.asked("Main")


@pytest.mark.parametrize("tries", [layoutsave.TRIES, 0], ids=["held open", "always changing"])
def test_an_unsaved_edit_is_kept_when_another_layout_is_opened(benches, full, monkeypatch, tries):
    hub, b = benches(1, {"Main": layout_doc([chart(1)]), "Other": layout_doc([chart(9)])})
    full("Main")
    monkeypatch.setattr(layoutsave, "TRIES", tries)
    b.title("chart-1", "typed", save=False)
    b.w._schedule_autosave()
    b.told.clear()
    b.w._open_layout(b.path("Other"))
    kept, = b.kept_aside()
    assert "typed" in Path(kept).read_text(encoding="utf-8")
    assert os.path.basename(kept) in b.told[-1] and "“Main”" in b.told[-1], b.told
    assert b.shown() == {"chart-9": "t9"}
    full(False)
    monkeypatch.setattr(layoutsave, "TRIES", 3)
    b.w._open_layout(kept)                     # …and can be opened
    assert b.shown()["chart-1"] == "typed"


def test_a_live_value_in_a_panel_s_settings_is_no_failure(benches, monkeypatch):
    """A plugin's panel can have one: then the screen is another one at every look (DESIGN §8.2,
    What stays open). It was saved all the same, so no copy is made and nothing is said."""
    hub, b = benches(1, {"Main": layout_doc([chart(1)]), "Other": layout_doc([chart(9)])})
    panel, n = b.d.panel("chart-1"), itertools.count()
    monkeypatch.setattr(panel, "state", lambda real=panel.state: {**real(), "reading": next(n)})
    b.told.clear()
    b.w._open_layout(b.path("Other"))
    assert b.told == ["Loaded Other.json"] and not b.kept_aside()


def test_an_unsaved_edit_that_cannot_be_kept_stays_on_the_screen(benches, full, monkeypatch):
    hub, b = benches(1, {"Main": layout_doc([chart(1)]), "Other": layout_doc([chart(9)])})
    full(True)
    b.title("chart-1", "typed")
    monkeypatch.setattr(b.w, "_keep_working_aside", lambda *a, **k: "")
    b.told.clear()
    b.w._open_layout(b.path("Other"))
    assert b.shown() == {"chart-1": "typed"} and "not opened" in b.told[-1], b.told
    full(False)
    b.save()
    assert b.filed() == {"chart-1": "typed"}


@pytest.mark.parametrize("behind", [0, 1, 2], ids=["in step", "behind", "behind, and has saved"])
def test_renamed_while_the_other_one_has_it_open(benches, monkeypatch, behind):
    """``behind``: A has changed something first. That is in B's file then and not on the screen,
    and the renamed layout holds what the file did."""
    hub, a, b = benches()
    b.title("chart-4", "B4")                   # (A is behind, and the base goes along)
    meet(a, b)
    if behind:                                 # (a copy of before is not the renamed one)
        a.w._navigator_edit("duplicate_layout", {"path": a.path()})
        a.title("chart-2", "A2")
        meet(a, b)
    if behind > 1:
        b.title("chart-4", "B4 again")
        meet(a, b)
    monkeypatch.setattr(app.QInputDialog, "getText", lambda *a, **k: ("Pumps", True))
    a.w._navigator_edit("rename_layout", {"path": a.path()})
    a.idle()
    meet(a, b)
    layouts = b.project.layouts()
    assert "Pumps" in layouts and "Main" not in layouts
    b.told.clear()
    b.title("chart-1", "B1")
    a.title("chart-3", "A3")
    meet(a, b)
    assert a.project.layouts() == b.project.layouts() == layouts
    assert "“Main”" in b.told[0] and "“Pumps”" in b.told[0]
    assert a.filed("Pumps") == b.filed("Pumps") == {
        "chart-1": "B1", "chart-2": "A2" if behind else "t2", "chart-3": "A3",
        "chart-4": "B4 again" if behind > 1 else "B4"}
    assert not a.asked("Pumps")


def test_a_record_that_could_not_go_up_goes_up_under_the_new_name(benches, monkeypatch):
    hub, b = benches(1)
    monkeypatch.setattr(b.w, "_republish_active_if_hub",
                        lambda: (_ for _ in ()).throw(OSError("project.json is held open")))
    b.title("chart-1", "B1")
    monkeypatch.setattr(app.QInputDialog, "getText", lambda *a, **k: ("Pumps", True))
    with pytest.raises(OSError):
        b.w._navigator_edit("rename_layout", {"path": b.path()})
    monkeypatch.delattr(b.w, "_republish_active_if_hub")
    b.save()
    meet(b)
    assert list(hub.record["layouts"]) == ["Pumps"] and "B1" in hub.record["layouts"]["Pumps"]


def test_deleted_elsewhere(benches):
    """Without an edit it stays deleted. With one it comes back, and is asked about."""
    hub, a, b = benches()
    a.w._active_layout_path = None
    a.project.delete_layout("Main")
    a.w._hub_records.edited(a.project)
    a.idle()
    meet(a, b)
    assert not os.path.exists(b.path())
    b.save()
    assert not os.path.exists(b.path())
    b.told.clear()
    b.title("chart-1", "B1")
    assert b.filed()["chart-1"] == "B1" and b.asked() == {"": ["deleted", "kept"]}
    assert "“Main”, or given it another name" in b.told[-1]
    b.title("chart-1", "B2")
    meet(a, b)
    b.restart()
    assert a.asked() and b.asked()
    b.title("chart-1", "B3")                   # B has seen the question, and goes on
    meet(a, b)
    assert a.filed()["chart-1"] == "B3" and not a.asked() and not b.asked()


def test_a_record_finishes_the_open(benches):
    """The app starts before the hub is there and shows what this PC has. A's change comes with
    the first record, and is shown, unless somebody has begun to work here."""
    hub, a, b = benches()
    b.stop()
    a.title("chart-1", "A1")
    b.start(online=False)
    b.save()
    b.connect()
    meet(a, b)
    assert b.shown()["chart-1"] == "A1" and not b.asked()
    b.title("chart-1", "B1")                   # the base is what is shown now
    meet(a, b)
    assert a.filed()["chart-1"] == "B1" and not a.asked()
    b.stop()
    a.title("chart-2", "A2")
    b.start(online=False)
    b.title("chart-3", "B3", save=False)
    b.connect()
    meet(a, b)
    assert b.shown()["chart-2"] == "t2" and b.shown()["chart-3"] == "B3"
    b.save()
    meet(a, b)
    assert a.filed()["chart-2"] == "A2" and a.filed()["chart-3"] == "B3" and not a.asked()


def test_a_copy_of_the_project_comes_while_the_layout_is_open(benches):
    """Until then a colleague's record replaces the file, as up to 1.4.6, and what it did not
    have is kept beside the project. From then on it is merged."""
    hub, a, b = benches(2, clone=False)
    b.title("chart-1", "B1")
    meet(a, b)
    a.reopen()
    hub.colleague(lambda d: d["layout"]["panels"][0].update(title="t1"))
    meet(a, b)
    assert b.filed()["chart-1"] == "t1"        # replaced
    b.title("chart-3", "B3")                   # puts in what was typed, not the rest
    assert b.filed()["chart-1"] == "t1" and b.filed()["chart-3"] == "B3"
    b.reopen()
    kept, = b.kept_aside()
    assert "B1" in Path(kept).read_text(encoding="utf-8") and os.path.basename(kept) in b.told[-1]
    b.make_clone()
    b.title("chart-2", "B2")
    hub.colleague(lambda d: d["layout"]["panels"][3].update(title="C4"))
    b.title("chart-1", "B1 now")
    meet(a, b)
    assert b.filed() == {"chart-1": "B1 now", "chart-2": "B2", "chart-3": "B3", "chart-4": "C4"}
    b.reopen()
    assert len(b.kept_aside()) == 1


def test_the_name_of_the_open_layout_is_a_save(benches, monkeypatch):
    """Add layout with the name of the one that is open makes the arrangement on the screen the
    shared one, as before. What colleagues have changed in the layout stays."""
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    b.title("chart-2", "B2", save=False)
    asked = []
    monkeypatch.setattr(app.QInputDialog, "getText", lambda *a, **k: ("main", True))
    monkeypatch.setattr(app.QMessageBox, "question", lambda _w, _title, text, *a: (
        asked.append(text), app.QMessageBox.Yes)[1])
    b.w._on_add_layout()
    b.idle()
    assert len(asked) == 1 and "the layout that is open" in asked[0]
    assert b.project.layouts() == ["Main"] and "Saved layout “Main”" in b.told
    b.save()
    assert b.filed() == {"chart-1": "A1", "chart-2": "B2", "chart-3": "t3", "chart-4": "t4"}
    assert b.doc()["arrangement"]["shared_by"] and not b.asked()


def test_an_arrangement_does_not_move_the_base(benches):
    """Reset, its undo and a Share change what is on the screen, or the file's arrangement, and
    nothing in the layout."""
    hub, a, b = benches()
    a.title("chart-1", "A1")
    meet(a, b)
    acts = b.w._arr_actions
    acts._apply(b.w._arranger.tree())          # (what Reset and its undo do)
    b.w._save_arrangement()
    b.save()
    acts.share(ask=False)
    b.idle()
    assert b.shown()["chart-1"] == "t1" and b.filed()["chart-1"] == "A1"
    b.title("chart-2", "B2")
    meet(a, b)
    assert a.filed()["chart-1"] == "A1" and a.filed()["chart-2"] == "B2" and not a.asked()
    assert a.doc()["arrangement"]["shared_by"]


# -- projects that are not a hub's -----------------------------------------------------------------

class Solo:
    """The project of a fresh data folder, in a window; with a ``remote``, one that colleagues
    have as well."""

    def __init__(self, make_window, folder, qapp, *layouts, remote=False):
        self.make_window, self.folder, self.qapp, self.told = make_window, folder, qapp, []
        self.start()
        if remote:
            for args in (["init", "-q", "-b", "main"], ["remote", "add", "origin", "/nowhere.git"]):
                subprocess.run(["git", "-C", self.p.path, *args], check=True)
        for name in layouts:
            self.w._add_layout_now(self.p.id, name, self.path(name), False)
            self.add(name)

    def start(self):
        w = self.w = self.make_window(app_dir=self.folder)
        assert pump(self.qapp, cond=lambda: w._autosave_on)
        w._autosave_timer.setInterval(10 ** 8)
        w.statusBar().messageChanged.connect(lambda m: self.told.append(m) if m else None)
        self.p = w._project_mgr.active

    def path(self, name):
        return self.p.layout_path(name)

    def add(self, title):
        self.w.dashboard.add_panel("chart", title=title)
        self.w._do_autosave()

    def titles(self, name):
        doc = json.loads(Path(self.path(name)).read_text(encoding="utf-8"))
        return [p["title"] for p in doc["layout"]["panels"]]

    def kept(self):
        folder = self.folder / "kept"
        return [str(folder / f) for f in os.listdir(folder)] if folder.exists() else []


@pytest.mark.parametrize("remote", [True, False], ids=["with a remote", "alone"])
def test_a_layout_that_the_user_deletes_is_not_kept(make_window, tmp_path, qapp, monkeypatch, remote):
    """It is still on the screen, and nothing has failed. What is changed there after that is
    in no layout, and is kept where colleagues have the project."""
    s = Solo(make_window, tmp_path / "solo", qapp, "One", "Two", "Three", remote=remote)
    monkeypatch.setattr(s.w, "_confirm", lambda *a: True)
    for name, edit in (("Three", False), ("Two", True)):
        s.w._open_layout(s.path(name))
        s.w._navigator_edit("delete_layout", {"path": s.path(name)})
        if edit:
            s.add("added after that")
        s.told.clear()
        s.w._open_layout(s.path("One"))
        if not (edit and remote):
            assert s.told == ["Loaded One.json"] and not s.kept()
    if remote:
        kept, = s.kept()
        assert "added after that" in Path(kept).read_text(encoding="utf-8")
        assert s.told[-1].startswith("The dashboard on screen was in no layout.")


@pytest.mark.parametrize("remote", [True, False], ids=["with a remote", "alone"])
def test_a_kept_copy_is_opened_as_a_layout_of_the_project(make_window, tmp_path, qapp, full, remote):
    """The copy itself stays as it is, and what is changed from then on is in the project."""
    s = Solo(make_window, tmp_path / "solo", qapp, "One", "Two", remote=remote)
    full("Two")
    s.add("mine")
    s.w._open_layout(s.path("One"))
    full(False)
    copy, = s.kept()
    assert "could not be saved" in s.told[-1] and os.path.basename(copy) in s.told[-1]
    before = Path(copy).read_bytes()
    s.w._open_layout(copy)
    new = s.w._active_layout_stem()
    assert new not in (None, "One", "Two") and f"“{new}”" in s.told[-1]
    assert ("colleagues" in s.told[-1]) == remote
    s.add("more")
    assert s.titles(new)[-2:] == ["mine", "more"] and Path(copy).read_bytes() == before
    s.w.close()
    s.start()
    assert s.w._active_layout_stem() == new and len(s.kept()) == 1


def test_opening_the_open_layout_again_leaves_window_and_instruments(make_window, tmp_path, qapp,
                                                                    monkeypatch):
    """In the navigator. Another layout of a project without colleagues brings its own, and so
    does a file that somebody picks. What the file says of the open one's can be older than what
    the user has switched off since."""
    s = Solo(make_window, tmp_path / "solo", qapp, "One", "Two")
    asked = []
    monkeypatch.setattr(s.w.manager, "request_devices", asked.append)
    monkeypatch.setattr(s.w, "restoreGeometry", asked.append)
    s.w.navigator._open_item({"t": "layout", "path": s.path("Two"), "active": True})
    assert not asked
    s.w._open_layout(s.path("Two"))
    assert len(asked) == 2
    s.w.navigator._open_item({"t": "layout", "path": s.path("One"), "active": False})
    assert len(asked) == 4


# -- a folder that another program syncs --------------------------------------------------------

def test_a_solo_project_in_a_shared_folder(make_window, tmp_path, qapp):
    """No hub and no git: another PC's ferroDAC has written the file through a sync program,
    while the app is open here, and while it is closed."""
    def start():
        w = make_window(app_dir=tmp_path / "solo")
        assert pump(qapp, cond=lambda: w._autosave_on)
        w._autosave_timer.setInterval(10 ** 8)
        return w

    def title(panel, text):
        w.dashboard.retitle_panel(w.dashboard.panel(panel), text)
        w.dashboard._emit_ports()
        w._do_autosave()

    def filed():
        return {p["id"]: p["title"] for p in json.loads(path.read_text(encoding="utf-8"))
                ["layout"]["panels"]}

    def the_other_pc(panel, text):
        doc = json.loads(path.read_text(encoding="utf-8"))
        next(p for p in doc["layout"]["panels"] if p["id"] == panel)["title"] = text
        put_file(str(path), json_bytes(doc))
    w = start()
    p = w._project_mgr.active
    path = Path(p.layout_path("Main"))
    w._add_layout_now(p.id, "Main", str(path), False)
    first, second = (w.dashboard.add_panel("chart", title=t) for t in ("one", "two"))
    title(second, "two")
    the_other_pc(first, "theirs")
    title(second, "mine")
    assert filed()[first] == "theirs" and filed()[second] == "mine"
    w.close()
    the_other_pc(first, "theirs, later")
    w = start()
    w._do_autosave()
    assert filed()[first] == "theirs, later"
    title(second, "mine, later")
    assert filed()[first] == "theirs, later" and filed()[second] == "mine, later"
