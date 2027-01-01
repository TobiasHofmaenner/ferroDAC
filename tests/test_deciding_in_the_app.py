"""Deciding in real windows (``ui/deciding.py``): a click in "Changes to decide" and what becomes
of the file, the screen, the hub, the history and the other PCs; the sign of a layout that has
changed since it was opened; the API on all that.

The window alone is tested in test_decide_window.py, the answers in test_sharedstate_answer.py
and test_decisions.py. Here it is about what can go wrong between them: a save that fails, a file
that is held open, a recording, a dialog, another project, a procedure that comes back.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import Counter

import pytest
from qtpy.QtWidgets import QDockWidget

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core import projectgit, projects
from ferrodac.core.projectgit import ProjectRepo
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.ui.decide import Actions
from ferrodac.ui.deciding import Deciding
from tests.harness.deciding import (ask, card, click, dropped, looked, panel, press, ranged, says,
                                    still, titled, window)
from tests.harness.two_windows import PID, Bench, Hub, chart, layout_doc, meet, pump

pytestmark = pytest.mark.ui
MAIN, PROCEDURES = "layouts/Main.json", "procedures/instances.json"


def gauge(**state) -> dict:
    return {"id": "gauge-1", "kind": "gauge", "title": "Load lock", "state": {
        "min": 0.0, "max": 100.0, "step": 0.0, "decimals": 1, "zones": "", "marker": None, **state}}


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.02, 0.05))
    monkeypatch.setattr(Deciding, "LOOK_MS", 20)
    monkeypatch.setattr(Deciding, "SHOW_MS", 60)
    monkeypatch.setattr(Deciding, "WAIT_MS", 20)
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def benches(qapp, make_window, tmp_path):
    """``benches("A", "B")``: these PCs, with one project of a hub open."""
    def make(*names, **more):
        hub = Hub({"Main": layout_doc([chart(1), chart(2), chart(3), gauge()]),
                   "Other": layout_doc([chart(9)])})
        out = [Bench(qapp, make_window, hub, n, tmp_path / n, **more) for n in names]
        meet(*out)
        for b in out:
            b.built = []                        # the layouts that were built on its screen
            real = b.d.import_layout
            b.d.import_layout = lambda *a, b=b, real=real, **k: (b.built.append(1), real(*a, **k))
            looked(b)
        return out
    return make


def both_title(a, b, panel="chart-1", *others) -> None:
    """A and B give a chart another title, and have not heard of each other."""
    a.title(panel, f"{panel} of A")
    b.title(panel, f"{panel} of B")
    meet(a, b, *others)


def commits(b) -> list:
    out = subprocess.run(["git", "-C", b.project.path, "log", "--format=%s"],
                         capture_output=True, text=True, check=True).stdout
    return out.splitlines()


# --- one choice ---------------------------------------------------------------------------------

def test_a_choice_reaches_the_file_the_screen_and_the_others(benches):
    a, b = benches("A", "B")
    both_title(a, b)
    assert a.raw() == b.raw() and [*a.asked()] == ["[chart-1]/title"]
    for x in (a, b):
        assert looked(x).count == 1 and x.w._deciding.chip.text() == "1 to decide"
        assert not x.w._deciding.chip.isHidden()
    window(a)
    was, used = a.shown()["chart-1"], a.filed()["chart-1"]
    other = ({"chart-1 of A", "chart-1 of B"} - {used}).pop()
    a.built.clear()
    click(a, "chart-1", other)
    assert a.filed()["chart-1"] == other and not a.asked()          # at once
    c = card(a, "chart-1")
    assert c.state == c.DONE and f"✓ “{other}” is in use. It goes to every PC." in \
        says(c).replace("  ", " ")
    assert pump(a.qapp, cond=lambda: a.shown()["chart-1"] == other)
    still(a)
    assert len(a.built) == (was != other)       # (the screen had it: nothing is built anew)
    assert a.w._deciding.chip.isHidden() and not a.w._seen.marks
    meet(a, b)
    assert b.raw() == a.raw() and not b.asked() and not looked(b).count
    b.reopen()
    assert b.shown()["chart-1"] == other
    for x in (a, b):                            # and nobody is asked again
        x.save()
    meet(a, b)
    assert not a.asked() and not b.asked()


def test_what_the_window_asks_of_the_app_is_all_there():
    """(The protocol is only looked at by the type checker, and the app is not checked there.)"""
    for name in vars(Actions):
        assert name.startswith("_") or callable(getattr(Deciding, name, None)), name


def test_two_choices_are_shown_at_once(benches):
    """And the value that is on the screen already costs nothing."""
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    ask(a, MAIN, titled("chart-2", "mine 2"), titled("chart-2", "theirs 2"))
    window(a)
    a.built.clear()
    click(a, "theirs 1", "mine 1")
    click(a, "theirs 2", "theirs 2")
    assert a.shown()["chart-1"] == "t1" and not a.built         # (not under the mouse)
    assert pump(a.qapp, cond=lambda: a.built)
    still(a)
    assert a.built == [1] and a.shown() == a.filed()
    assert (a.shown()["chart-1"], a.shown()["chart-2"]) == ("mine 1", "theirs 2")


def test_it_is_shown_when_the_window_is_closed(benches, monkeypatch):
    monkeypatch.setattr(Deciding, "SHOW_MS", 60_000)
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    w = window(a)
    click(a, "theirs 1", "mine 1")
    still(a)
    assert a.shown()["chart-1"] == "t1"
    w.close()
    assert pump(a.qapp, cond=lambda: a.shown()["chart-1"] == "mine 1")


def test_taken_back_before_it_was_shown(benches):
    """The screen has what the file has again: nothing is built."""
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"), mine_later=True)
    a.reopen()
    assert a.shown()["chart-1"] == "mine 1"
    window(a)
    a.built.clear()
    click(a, "mine 1", "theirs 1")
    press(card(a, "mine 1"), "Choose again")
    click(a, "mine 1", "mine 1")
    assert a.filed()["chart-1"] == "mine 1"
    still(a)
    assert not a.built and a.shown()["chart-1"] == "mine 1"
    a.title("chart-1", "typed after that")
    assert not a.asked() and a.filed()["chart-1"] == "typed after that"


def test_keep_all_is_one_write_and_one_commit(benches, monkeypatch):
    (a,) = benches("A")
    for i in (1, 2, 3):
        ask(a, MAIN, titled(f"chart-{i}", f"mine {i}"), titled(f"chart-{i}", f"theirs {i}"))
    ask(a, "project.json", lambda d: d.update(description="mine"),
        lambda d: d.update(description="theirs"))
    a.reopen()                                  # (the screen shows what is in use)
    w = window(a)
    assert len(w._cards) == 4 and a.w._deciding.chip.text() == "4 to decide"
    written, real = Counter(), projects.put_file

    def put_file(path, raw, *more):
        written[os.path.basename(path)] += 1
        return real(path, raw, *more)
    for module in ("projects", "layoutsave"):
        monkeypatch.setattr(f"ferrodac.core.{module}.put_file", put_file)
    a.built.clear()
    had = commits(a)
    next(h for h in w._heads if h.all is not None).all.click()
    assert all(c.state == c.DONE for c in w._cards)
    a.idle()
    still(a)
    assert written["Main.json"] == 1 and not a.built
    assert commits(a)[:-len(had)] == ["Decided: 4 questions"]
    assert a.w._deciding.chip.isHidden() and not a.asked()
    assert "_conflicts" not in a.project.path and looked(a).count == 0


# --- what was typed ---------------------------------------------------------------------------------

def test_what_was_typed_is_saved_first(benches):
    """The user has just typed the value that is asked about: that was the answer, and the card
    does not decide against it."""
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    a.reopen()
    window(a)
    a.title("chart-1", "typed", save=False)
    a.title("chart-2", "typed too", save=False)
    click(a, "theirs 1", "mine 1")
    assert "You have changed this since. Please choose again." in says(card(a, "theirs 1"))
    assert a.filed()["chart-1"] == "typed" and a.filed()["chart-2"] == "typed too"
    still(a)
    assert a.shown()["chart-1"] == "typed" and a.shown()["chart-2"] == "typed too"


def test_something_else_was_typed(benches):
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    window(a)
    a.title("chart-2", "typed", save=False)
    click(a, "theirs 1", "mine 1")
    assert pump(a.qapp, cond=lambda: a.shown()["chart-1"] == "mine 1")
    assert a.filed()["chart-2"] == a.shown()["chart-2"] == "typed"


def test_opening_the_window_saves_what_was_typed(benches):
    """Two typed the same value: the question exists once this screen is saved, and the window
    that is opened now shows it."""
    a, b = benches("A", "B")
    b.title("chart-1", "of B")
    meet(a, b)
    a.title("chart-1", "of A", save=False)
    assert not looked(a).count
    window(a)
    assert pump(a.qapp, cond=lambda: a.w._deciding.window._cards)
    assert "of A" in says(a.w._deciding.window) and a.filed()["chart-1"] == "of A"


# --- what can go wrong ---------------------------------------------------------------------------------

def test_a_save_that_fails(benches, monkeypatch):
    """Nothing is decided on top of something that is not in the file."""
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    window(a)
    a.title("chart-2", "typed", save=False)
    raw, real = a.raw(), a.w._autosave_named_layout

    def full(path):
        raise OSError(28, "No space left on device")
    a.w._autosave_named_layout = full
    click(a, "theirs 1", "mine 1")
    assert "Not done: your last change could not be saved. Try again." in says(card(a, "theirs 1"))
    assert a.raw() == raw and looked(a).count == 1
    still(a)
    assert a.shown()["chart-2"] == "typed" and a.shown()["chart-1"] == "t1"
    a.w._autosave_named_layout = real
    press(card(a, "theirs 1"), "Look again")
    click(a, "theirs 1", "mine 1")
    assert pump(a.qapp, cond=lambda: a.shown()["chart-1"] == "mine 1")
    assert a.filed()["chart-2"] == "typed"


@pytest.mark.parametrize("rel", [MAIN, PROCEDURES])
def test_a_file_that_another_program_holds_open(benches, monkeypatch, rel):
    (a,) = benches("A")
    if rel == MAIN:
        ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    else:
        a.w.procedures.add("pumpdown", trust=True)
        ask(a, rel, named("mine 1"), named("theirs 1"))
    window(a)
    path, real = a.project.file_path(rel), os.replace
    with open(path, "rb") as fh:
        raw = fh.read()

    def replace(src, dst, **kw):
        if os.path.abspath(str(dst)) == os.path.abspath(path):
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real(src, dst, **kw)

    def to_write(name, mode="r", *more, real=open, **kw):
        if "+" in mode and os.path.abspath(str(name)) == os.path.abspath(path):
            raise PermissionError(13, "The process cannot access the file", str(name))
        return real(name, mode, *more, **kw)
    with monkeypatch.context() as held:
        held.setattr(os, "replace", replace)
        held.setattr("builtins.open", to_write)
        click(a, "theirs 1", "mine 1")
    assert "Not done: another program has" in says(card(a, "theirs 1"))
    with open(path, "rb") as fh:
        assert fh.read() == raw
    still(a)
    assert looked(a).count == 1
    press(card(a, "theirs 1"), "Look again")
    click(a, "theirs 1", "mine 1")
    still(a)
    assert not looked(a).count


@pytest.mark.parametrize("what", ["recording", "procedure"])
def test_nothing_is_built_anew_during_a_measurement(benches, monkeypatch, what):
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    ask(a, MAIN, titled("chart-2", "mine 2"), titled("chart-2", "theirs 2"))
    w = window(a)
    running = [1]
    if what == "recording":
        a.w._recording._open_mid = "rec"
    else:
        state = type("S", (), {"running": property(lambda _s: bool(running))})()
        monkeypatch.setattr(a.w.procedures.runner, "states", lambda: {"p": state})
    a.built.clear()
    click(a, "theirs 1", "mine 1")
    click(a, "theirs 2", "theirs 2")
    assert a.filed()["chart-1"] == "mine 1"                     # the others have it at once
    text = f"This screen shows it when the {what} has ended."
    assert text in says(card(a, "theirs 1"))
    still(a)
    assert text in says(card(a, "theirs 1")) and not a.built and a.shown()["chart-1"] == "t1"
    with monkeypatch.context() as m:                            # (nor is the file read all the time)
        read = []
        m.setattr(a.w._deciding, "_on_screen", lambda path: read.append(path))
        still(a, 0.6)
        assert not read and a.w._deciding._show_timer.isActive()
    assert a.w._deciding.changed.isHidden()                     # (that was the user himself)
    a.title("chart-3", "typed meanwhile")
    assert a.filed()["chart-1"] == "mine 1" and not a.asked()
    w.close()
    still(a)
    assert not a.built
    a.w._recording._open_mid = None
    running.clear()
    assert pump(a.qapp, cond=lambda: a.shown()["chart-1"] == "mine 1")
    still(a)
    assert a.built == [1] and a.shown() == a.filed() and a.shown()["chart-3"] == "typed meanwhile"


def test_a_dialog_a_menu_or_the_mouse(benches, monkeypatch):
    from qtpy.QtWidgets import QDialog, QMenu

    from ferrodac.ui import deciding
    (a,) = benches("A")
    for i in (1, 2, 3):
        ask(a, MAIN, titled(f"chart-{i}", f"mine {i}"), titled(f"chart-{i}", f"theirs {i}"))
    window(a)

    def waits(n, ends):
        click(a, f"theirs {n}", f"mine {n}")
        still(a)
        assert a.shown()[f"chart-{n}"] != f"mine {n}" == a.filed()[f"chart-{n}"]
        ends()
        assert pump(a.qapp, cond=lambda: a.shown()[f"chart-{n}"] == f"mine {n}")
    dialog = QDialog(a.w)
    dialog.setModal(True)
    dialog.show()
    waits(1, dialog.close)
    menu = QMenu(a.w)
    menu.addAction("x")
    menu.popup(a.w.pos())
    waits(2, menu.close)
    down = [1]
    monkeypatch.setattr(deciding, "mouse_is_up", lambda: not down)
    waits(3, down.clear)


def test_another_project_is_opened(benches):
    """The window shows that one. A click or a call for the first one is refused, and what was
    chosen there is not built onto the other's screen."""
    (a,) = benches("A")
    for i in (1, 2):
        ask(a, MAIN, titled(f"chart-{i}", f"mine {i}"), titled(f"chart-{i}", f"theirs {i}"))
    w = window(a)
    old = {c.q.title: c.q for c in w._cards}
    click(a, "theirs 1", "mine 1")
    other = next(p.id for p in a.w._project_mgr.projects() if p.id != PID)
    raw = a.raw()
    a.w._switch_project(other)
    assert a.w._deciding.chip.isHidden() and not w._cards and "Looking for changes" in says(w)
    a.built.clear()
    q = old["Chart “theirs 2” › title"]
    for d in (a.w._deciding.choose(q, 0), a.w._deciding.choose_again(q, 0, 1),
              a.w._deciding.keep_all([q])[q.id]):
        assert not d.ok and d.text == "This belongs to another project. Open that one first."
    assert a.raw() == raw
    looked(a)
    still(a)
    assert not a.built and "Nothing to decide" in says(w) and w.pid == other
    a.w._switch_project(PID)
    looked(a)
    assert a.shown()["chart-1"] == "mine 1" and [c.q.title for c in w._cards] == [
        "Chart “theirs 2” › title"]


def test_somebody_else_was_faster(benches):
    (a,) = benches("A")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    ask(a, MAIN, titled("chart-2", "mine 2"), titled("chart-2", "theirs 2"))
    w = window(a)
    doc = a.doc()                               # the record with his answer has just come in
    panel(doc, "chart-1")["title"] = "a third one"
    doc["_conflicts"] = [m for m in doc["_conflicts"] if "chart-1" not in m["field"]]
    projects.put_file(a.path(), json.dumps(doc, indent=2).encode())
    click(a, "theirs 1", "mine 1")
    assert "Somebody has just changed this. Please look again." in says(card(a, "theirs 1"))
    assert a.filed()["chart-1"] == "a third one"
    os.remove(a.path())
    a.w._autosave_on = False                    # (the next save would write it again)
    click(a, "theirs 2", "mine 2")
    assert "This layout is not there any more." in says(w)


@pytest.mark.parametrize("then", ["another name", "deleted"])
def test_a_layout_that_goes_while_its_card_is_open(benches, then):
    """Nobody has decided anything. In a layout with another name it is asked there."""
    (a,) = benches("A")
    ask(a, "layouts/Other.json", titled("chart-9", "mine"), titled("chart-9", "theirs"))
    w = window(a)
    if then == "deleted":
        a.project.delete_layout("Other")
    else:
        a.project.rename_layout("Other", "Survey")
    looked(a)
    first, *others = w._cards
    assert "This layout is not there any more." in says(first) and "Decided" not in says(w)
    assert ["Layout “Survey”" in says(c) for c in others] == ([] if then == "deleted" else [True])


# --- more than a title --------------------------------------------------------------------------------

def test_a_chart_that_one_deleted_and_the_other_changed(benches):
    (a,) = benches("A")
    ask(a, MAIN, dropped("gauge-1"), ranged(10.0))
    ask(a, MAIN, titled("chart-1", "mine 1"), dropped("chart-1"))
    a.reopen()
    assert {"gauge-1", "chart-1"} <= a.shown().keys()           # (what one has changed stays)
    w = window(a)
    c = card(a, "Load lock")
    click(a, "Load lock", "Delete")
    assert "Delete the gauge “Load lock” on every PC?" in w._box.text()
    next(b for b in w._box.buttons() if b.text() == "Delete").click()
    assert pump(a.qapp, cond=lambda: c.state == c.DONE)
    assert "gauge-1" not in a.filed()
    a.built.clear()
    click(a, "mine 1", "Keep")
    assert pump(a.qapp, cond=lambda: "gauge-1" not in a.shown())
    still(a)
    assert a.built == [1] and a.shown()["chart-1"] == "mine 1" and not a.asked()


@pytest.mark.parametrize("is_open", [True, False])
def test_a_whole_layout(benches, is_open):
    (a,) = benches("A")
    name = "Main" if is_open else "Other"
    ask(a, f"layouts/{name}.json", None, titled("chart-1" if is_open else "chart-9", "theirs"))
    w = window(a)
    a.w._recording._open_mid = "rec"
    (c,) = w._cards

    def delete():
        click(a, f"Layout “{name}”", "Delete")
        next(b for b in w._box.buttons() if b.text() == "Delete").click()
        assert pump(a.qapp, cond=lambda: w._box is None and c.state != c.OPEN)
    delete()
    if is_open:                                 # its charts would go in the middle of it
        assert "Not now: a recording is running" in says(c) and os.path.exists(a.path(name))
        a.w._recording._open_mid = None
        press(c, "Look again")
        delete()
    a.w._recording._open_mid = None
    assert c.state == c.DONE and not os.path.exists(a.path(name))
    assert a.w._active_layout_path == a.path("Other" if is_open else "Main")
    assert a.w._loaded_from(a.w._active_layout_path)
    a.save()
    a.idle()
    assert not os.path.exists(a.path(name)) and name not in a.hub.record["layouts"]


def test_the_others_changes_come_onto_the_screen_with_it(benches):
    """That is said once."""
    a, b = benches("A", "B")
    ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    a.hub.colleague(titled("chart-2", "of a colleague"))
    meet(a, b)
    assert "chart-2" in a.shown() and a.shown()["chart-2"] == "t2"
    looked(a)
    window(a)
    a.told.clear()
    click(a, "theirs 1", "mine 1")
    assert pump(a.qapp, cond=lambda: a.shown()["chart-2"] == "of a colleague")
    still(a)
    assert len({m for m in a.told if "Also changed in it: 1 value by colleagues" in m}) == 1


# --- procedures -----------------------------------------------------------------------------------------

def instance(**what):
    return lambda doc: doc["instances"][0].update(what)


def named(text: str):
    return instance(name=text)


def gone(doc: dict) -> None:
    doc["instances"] = []


def rebound(source: str):
    return lambda doc: doc["instances"][0].setdefault("bindings", {}).update(pressure=source)


@pytest.mark.parametrize("mine, theirs, pick, stays_on, there", [
    (instance(file="procedures/a.py"), instance(file="procedures/b.py"), "a.py", False, True),
    (instance(file="procedures/a.py"), instance(file="procedures/b.py"), "b.py", True, True),
    (instance(params={"limit": 1.0}), instance(params={"limit": 2.0}), "1", True, True),
    (instance(watch="live"), instance(watch={"t0": 1.7e9, "t1": None}), "Live", True, True),
    (named("mine"), named("theirs"), "mine", True, True),
    (rebound("dev/a"), rebound("dev/b"), "a", True, True),
    (gone, named("theirs"), "Keep", False, True),
    (gone, named("theirs"), "Delete", None, False),
    (named("mine"), gone, "Keep", False, True),
], ids=["another script", "the same script", "settings", "watch window", "name", "channel",
        "deleted here, kept", "deleted here, stays", "deleted there, kept"])
def test_a_procedure_that_was_switched_on(benches, mine, theirs, pick, stays_on, there):
    """The one click here that could move hardware. Every kind of answer in instances.json: one
    that comes back, or runs another script, is switched off on this PC before the file says
    so; a name, a setting or a channel is no reason to."""
    (a,) = benches("A")
    host = a.w.procedures
    pid = host.add("pumpdown", trust=True)
    assert host.set_enabled(pid, True, trust=True)
    local = os.path.join(a.project.path, "procedures", "local.json")

    def switched_on():
        with open(local, encoding="utf-8") as fh:
            return bool(json.load(fh)["enabled"].get(pid))
    assert pump(a.qapp, cond=switched_on)
    ask(a, PROCEDURES, mine, theirs)
    comes_back = host.entry(pid) is None            # (a deleted one is out of the list till then)
    with open(local, encoding="utf-8") as fh:       # (a merge switches it off; it was switched
        data = json.load(fh)                        # on again by hand, or is a 1.4.x's)
    data["enabled"][pid] = True
    host.runner._log(a.project.path)._data["enabled"][pid] = True
    with open(local, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    w = window(a)
    (c,) = w._cards
    path, when_written, real = a.project.file_path(PROCEDURES), [], projects.put_file

    def put_file(to, raw, *more):
        if os.path.abspath(to) == os.path.abspath(path):
            when_written.append(switched_on())
        return real(to, raw, *more)
    with pytest.MonkeyPatch.context() as mp:
        for module in ("projects", "layoutsave"):
            mp.setattr(f"ferrodac.core.{module}.put_file", put_file)
        c._rows[next(x.n for x in c.q.choices if pick in x.text)][2].click()
        if w._box is not None:
            next(b for b in w._box.buttons() if b.text() == "Delete").click()
            assert pump(a.qapp, cond=lambda: c.state == c.DONE)
    assert c.state == c.DONE, says(c)
    assert (host.entry(pid) is not None) == there
    if stays_on is not None:
        assert when_written == [stays_on] and switched_on() == stays_on
        assert ("Switched off on this PC" in says(c)) == (not stays_on)
        assert pump(a.qapp, cond=lambda: host.state(pid) is not None)
        still(a)
        assert host.state(pid).enabled == stays_on
        if not (stays_on or comes_back):
            assert "Changes to decide" in host.state(pid).disabled_reason
    assert not looked(a).count


# --- several PCs ------------------------------------------------------------------------------------------

def signs(*benches) -> list:
    """What the chip of each says."""
    for b in benches:
        looked(b)
    return [None if b.w._deciding.chip.isHidden() else b.w._deciding.chip.text() for b in benches]


def test_three_pcs_at_one_hub(benches):
    """Who has typed one of the values has the chip, and the third one finds the question in the
    window. Any of them may answer it."""
    a, b, c = benches("A", "B", "C")
    a.title("chart-1", "of A")
    b.title("chart-1", "of B")
    meet(a, b, c)
    assert signs(a, b, c) == ["1 to decide", "1 to decide", None]
    assert (sign(a), sign(b), sign(c)) == ("", "", "1 value")   # (one of the two at each PC)
    window(c)
    assert "1 more, changed on other PCs" in says(c.w._deciding.window)
    click(c, "of ", "of A")
    c.idle()
    meet(a, b, c)
    assert sign(a) == "" and sign(b) == "1 value"   # (what B has typed is not in use any more)
    for x in (a, b, c):
        x.reopen()
    assert signs(a, b, c) == [None] * 3
    assert all(x.shown()["chart-1"] == "of A" and not x.asked() for x in (a, b, c))
    assert a.raw() == b.raw() == c.raw()


def test_choosing_again_when_somebody_else_has_chosen_since(benches):
    """A has chosen one of three titles, and then C has set another. The card of A still says what
    A has chosen; whoever chooses again there has not seen what C did, and does not replace it."""
    a, b, c = benches("A", "B", "C")
    for x in (a, b, c):
        x.title("chart-1", f"of {x.name}")
    meet(a, b, c)
    window(a)
    click(a, "", "of A")
    still(a)
    meet(a, b, c)
    c.reopen()
    c.title("chart-1", "of C")
    meet(a, b, c)
    looked(a)
    press(card(a, ""), "Choose again")
    click(a, "", "of B")
    still(a)
    meet(a, b, c)
    assert {x.filed()["chart-1"] for x in (a, b, c)} == {"of C"} and signs(a, b, c) == [None] * 3
    shown = says(card(a, ""))
    assert "This was changed after your choice. It stays as it is now." in shown
    assert "Choose again" not in shown and "“of B”" not in shown


def test_a_pc_that_was_away(benches):
    """Who comes back with a change of his own merges it, and has the chip; also when the others
    are older versions, which do not say who they are."""
    a, b, c = benches("A", "B", "C")
    a.disconnect()
    a.title("chart-1", "of A")
    b.title("chart-1", "of B")
    a.hub.colleague(titled("chart-2", "of a 1.4"))
    a.title("chart-2", "two of A")
    a.connect()
    a.save()
    meet(a, b, c)
    assert signs(a, b, c) == ["2 to decide", "1 to decide", None]


def test_a_question_is_not_listed_as_gone_as_well(benches):
    """A has deleted what B has changed, so it is there again at A, with a question. That is
    not "1 change made here is gone again" on top, in the status bar or in the window; not
    either when somebody has decided against A."""
    a, b = benches("A", "B")
    for sink in "chart-1", "gauge-1":                   # (that one goes with the gauge)
        a.d.set_route("dev/ch1", sink, True)
    a.save()
    meet(a, b)
    b.reopen()
    a.title("chart-1", "of A")
    a.delete("gauge-1")
    b.title("chart-1", "of B")
    b.d.panel("gauge-1").apply_config({"max": 10.0})
    b.save()
    a.told.clear()
    meet(a, b)
    assert [*a.asked()] == ["[chart-1]/title", "[gauge-1]"] and a.raw() == b.raw()
    assert pump(a.qapp, cond=lambda: any("2 changes meet" in t for t in a.told))
    assert not any("gone again" in t for t in a.told)
    assert (looked(a).count, looked(a).gone) == (2, ())
    window(a)
    next(h for h in a.w._deciding.window._heads if h.all is not None).all.click()
    a.idle()
    assert not a.asked() and looked(a).gone == ()


def test_two_answer_at_once(benches):
    """Each has pressed his own before he heard of the other. That is a question again, and not
    a value that is lost; and the same answer from both is none."""
    a, b = benches("A", "B")
    both_title(a, b)
    both_title(a, b, "chart-2")
    for x, one, two in ((a, "chart-1 of A", "chart-2 of A"), (b, "chart-1 of B", "chart-2 of A")):
        window(x)
        for text in (one, two):
            (c,) = [c for c in x.w._deciding.window._cards if text in says(c)]
            c._rows[next(y.n for y in c.q.choices if text in y.text)][2].click()
        assert pump(x.qapp, cond=lambda x=x: x.shown() == x.filed())
        x.idle()
    meet(a, b)
    assert signs(a, b) == ["1 to decide"] * 2
    assert a.asked() == b.asked() and list(a.asked().values()) == [["chart-1 of A", "chart-1 of B"]]
    assert a.filed()["chart-2"] == b.filed()["chart-2"] == "chart-2 of A"


def test_the_line_when_a_layout_is_opened(benches):
    """Once, and only to somebody who is asked himself."""
    line = "Layout “Main” has values to decide (click “to decide”, below right)"
    a, b, c = benches("A", "B", "C")
    both_title(a, b, "chart-1", c)
    for x in (a, b, c):
        looked(x)
        x.told.clear()
        x.w._deciding.switched()
        x.reopen()
        looked(x)
        looked(x)
        still(x)
    assert [len([m for m in x.told if m == line]) for x in (a, b, c)] == [1, 1, 0]


@pytest.mark.parametrize("where", ["opened", "saved"])
def test_a_line_that_was_read_does_not_come_back(benches, where):
    """Both lines lead to the window. Once somebody has been there, and has decided, they are
    wrong: they say that there is something to decide, or which value counts now."""
    a, b = benches("A", "B")
    if where == "opened":
        ask(a, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
        a.w._deciding.switched()
        a.reopen()
        looked(a)
        line = "Layout “Main” has values to decide"
    else:
        b.title("chart-1", "theirs 1")
        b.idle()
        a.deliver()
        a.title("chart-1", "mine 1")
        line = "In layout “Main” others had changed the same"
    bar = a.w.statusBar()
    bar.clearMessage()
    still(a, 0.1)
    assert line in bar.currentMessage()             # (so it does come back until then)
    window(a)
    assert line not in bar.currentMessage()
    click(a, "", "theirs 1" if where == "saved" else "mine 1")
    a.idle()
    a.w._deciding.window.close()
    a.told.clear()
    for _ in range(3):
        bar.showMessage("a commit")
        bar.clearMessage()
        still(a, 0.1)
    assert not [t for t in a.told if line in t] and line not in bar.currentMessage()


def test_the_line_goes_when_another_pc_has_decided(benches):
    a, b = benches("A", "B")
    both_title(a, b)
    a.w._deciding.switched()
    a.reopen()
    looked(a)
    bar, line = a.w.statusBar(), "Layout “Main” has values to decide"
    bar.clearMessage()
    still(a, 0.1)
    assert line in bar.currentMessage()
    window(b)
    click(b, "", "of A")
    b.idle()
    meet(a, b)
    looked(a)
    bar.clearMessage()
    still(a, 0.1)
    assert not a.asked() and line not in bar.currentMessage()


class Solo(Bench):
    """A PC that has the project as a folder of its own list, and no hub."""

    def __init__(self, qapp, make_window, name, home, folder):
        self.qapp, self.make_window, self.name = qapp, make_window, name
        self.dir, self.queue, self.told, self.folder = str(home), [], [], str(folder)
        self.hub, self.built = Hub({}), []
        self.start(online=False)
        self.w._git_identity = lambda: (name, f"{name}@example.com")
        self.w._project_mgr.track(self.folder)
        self.w._switch_project(PID)
        self.save()


def folder_with_project(folder) -> None:
    """One that ferroDAC has made, with a layout in it, and no git."""
    os.makedirs(folder / "layouts")
    (folder / "project.json").write_text(json.dumps({
        "schema": 1, "id": PID, "name": "Shared", "created": "2026-12-01T08:00:00",
        "modified": "2026-12-01T08:00:00"}, indent=2))
    (folder / MAIN).write_text(json.dumps(layout_doc([chart(1), chart(2), gauge()]), indent=2))


def open_main(b) -> None:
    b.w._open_layout(b.path())
    b.save()
    looked(b)
    assert {"chart-1", "chart-2"} <= b.shown().keys()


def test_git_alone(qapp, make_window, tmp_path, monkeypatch):
    """Three PCs that push and pull in the History window, without a hub. Who merges has the
    chip, and so has the other one who has typed; nobody has to know about git to answer."""
    now = ["Anna"]                              # (one at a time; the computer is the same)
    monkeypatch.setattr(projectgit, "bench_id", lambda: f"ferrodac@{now[0]}")
    url = str(tmp_path / "hub.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", url], check=True)
    folder_with_project(tmp_path / "Anna" / "p")
    first = ProjectRepo(str(tmp_path / "Anna" / "p"))
    first.init()
    first.set_remote(url, allow_local=True)
    assert first.commit("Start", author=("Anna", "a@example.com")) and first.push()[0]
    pcs = []
    for name in ("Anna", "Ben", "Cara"):
        now[:] = [name]
        folder = tmp_path / name / "p"
        if name != "Anna":
            ProjectRepo.clone(url, str(folder), allow_local=True)
        pcs.append(Solo(qapp, make_window, name, tmp_path / name / "app", folder))
        open_main(pcs[-1])

    def exchange(b) -> None:                    # what "Pull" and "Push" do
        now[:] = [b.name]
        b.idle()
        repo = ProjectRepo(b.project.path)
        res = repo.pull(author=b.w._git_identity())
        assert res.ok, res.message
        b.w._project_sync.took(PID, res)
        assert repo.push()[0]
        b.idle()
    for b in pcs:
        exchange(b)
    anna, ben, cara = pcs
    for b in (anna, ben):
        now[:] = [b.name]
        b.title("chart-1", f"of {b.name}")
    for b in (anna, ben, cara, anna):
        exchange(b)
    assert signs(*pcs) == ["1 to decide", "1 to decide", None]
    window(anna)
    now[:] = ["Anna"]
    click(anna, "of ", "of Anna")
    still(anna)
    for b in (anna, ben, cara):
        exchange(b)
    assert signs(*pcs) == [None] * 3 and anna.raw() == ben.raw() == cara.raw()
    assert anna.filed()["chart-1"] == anna.shown()["chart-1"] == "of Anna"
    assert sign(ben) and sign(cara)             # (theirs is another one: "Show")
    (said,) = [c for c in commits(cara) if c.startswith("Decided: ")]
    assert said in ("Decided: Chart “of Ben” › title", "Decided: Chart “of Anna” › title"), \
        "by the name it had then: within one second either of them counts"


def test_a_folder_that_two_pcs_share(qapp, make_window, tmp_path, monkeypatch):
    """By a network drive or a sync tool: no hub, and git is not even installed. Nobody tells
    the other PC; it looks when somebody comes back to the window."""
    monkeypatch.setenv("PATH", str(tmp_path))
    folder = tmp_path / "share" / "p"
    folder_with_project(folder)
    anna, ben = (Solo(qapp, make_window, n, tmp_path / n, folder) for n in ("Anna", "Ben"))
    for b in (anna, ben):
        open_main(b)
    anna.title("chart-1", "of Anna")
    ben.title("chart-1", "of Ben")
    # (who has typed the value that Ben has found in the file is not known without a hub and git)
    assert signs(anna, ben) == [None, "1 to decide"] and sign(anna) == "1 value"
    window(anna)
    click(anna, "of Ben", "of Anna")
    still(anna)
    assert anna.shown()["chart-1"] == ben.filed()["chart-1"] == "of Anna"
    assert signs(anna, ben) == [None, None]
    assert ben.shown()["chart-1"] == "of Ben" and sign(ben) == "1 value"
    ben.title("chart-2", "two")                 # his next save does not ask again
    assert not ben.asked() and ben.filed()["chart-1"] == "of Anna"
    ben.w._deciding.changed.click()
    assert pump(qapp, cond=lambda: ben.shown()["chart-1"] == "of Anna") and sign(ben) == ""
    assert not (folder / ".git").exists()


# --- the sign --------------------------------------------------------------------------------------------------

def sign(b) -> str:
    """"" or what it says has changed."""
    looked(b)
    chip = b.w._deciding.changed
    assert chip.isHidden() == (not b.w._deciding.news)
    return "" if chip.isHidden() else chip.toolTip().split(" by colleagues")[0]


def test_the_sign_says_what_others_have_changed(benches):
    (a,) = benches("A")
    assert sign(a) == ""
    a.hub.colleague(titled("chart-2", "theirs"))
    a.hub.colleague(lambda d: d["layout"]["panels"].append(chart(7)))
    a.deliver()
    assert sign(a) == "1 value and 1 new chart"
    assert a.w._deciding.changed.text() == "Changed since you opened it · Show"
    a.title("chart-1", "mine")                      # (the same after a save of ours)
    assert sign(a) == "1 value and 1 new chart"
    a.title("chart-3", "being typed", save=False)
    a.built.clear()
    a.w._deciding.changed.click()
    assert pump(a.qapp, cond=lambda: a.built)
    a.idle()
    assert sign(a) == "" and a.built == [1]
    assert a.shown() == a.filed() == {
        "chart-1": "mine", "chart-2": "theirs", "chart-3": "being typed", "chart-7": "t7",
        "gauge-1": "Load lock"}


def test_the_signs_do_not_move_what_stands_there_always(benches):
    """They stand left of the hub's state, so that it stays where it is when they come and go."""
    a, b = benches("A", "B")
    a.w.show()
    still(a, 0.05)
    at = a.w.sync_status.geometry().right()
    both_title(a, b)
    a.hub.colleague(titled("chart-2", "theirs"))
    a.deliver()
    assert sign(a) and signs(a) == ["1 to decide"]
    still(a, 0.05)
    d = a.w._deciding
    left = [w.geometry().left() for w in (d.changed, d.chip, a.w.sync_status)]
    assert left == sorted(left)
    assert a.w.sync_status.geometry().right() == at


def test_the_sign_goes_by_itself(benches):
    (a,) = benches("A")
    for end in (lambda: a.hub.colleague(titled("chart-2", "t2")),       # (he takes it back)
                lambda: a.title("chart-2", "theirs"),                   # (typed here as well)
                a.reopen):
        a.title("chart-2", "t2")
        a.hub.colleague(titled("chart-2", "theirs"))
        a.deliver()
        assert sign(a) == "1 value"
        end()
        a.deliver()
        assert sign(a) == ""


def test_the_sign_is_not_lit_by_what_was_done_here(benches):
    (a,) = benches("A")
    d = a.w.dashboard
    steps = {
        "a title": lambda: a.title("chart-1", "x", save=False),
        "a new chart": lambda: d.add_panel("chart"),
        "a deleted one": lambda: a.delete("chart-3", save=False),
        "a new slider": lambda: d.add_panel("slider"),
        "a slider that is moved": lambda: next(
            p for p in d._panels.values() if p.kind == "slider").set_state({"value": 0.7}),
        "a gauge's range": lambda: d.panel("gauge-1").set_state(gauge(max=5.0)["state"]),
        "another arrangement": lambda: next(iter(a.w.findChildren(QDockWidget))).setFloating(True),
    }
    for name, step in steps.items():
        step()
        d._emit_ports()
        assert sign(a) == "", name
        a.save()
        assert sign(a) == "", name
        a.deliver()
        assert sign(a) == "", name


def test_the_sign_leaves_questions_to_the_other_chip(benches):
    a, b = benches("A", "B")
    both_title(a, b)
    assert signs(a, b) == ["1 to decide"] * 2 and sign(a) == sign(b) == ""
    for x in (a, b):                                # also while the choice is not shown yet
        x.w._deciding.SHOW_MS = 60_000
    window(a)
    c = a.w._deciding.window._cards[0]
    c._rows[next(x.n for x in c.q.choices if x.text not in (a.shown()["chart-1"],))][2].click()
    assert sign(a) == "" and a.shown()["chart-1"] != a.filed()["chart-1"]
    meet(a, b)                                      # B did not do that: he is told
    assert sign(b) == ("" if b.shown()["chart-1"] == b.filed()["chart-1"] else "1 value")


def test_the_sign_ignores_what_this_version_cannot_show(benches):
    """A panel of a newer version is in the file and stays there. Nothing is to be seen of it
    here, also after a restart."""
    (a,) = benches("A")
    a.hub.colleague(lambda d: (
        d["layout"]["panels"].append({"id": "hologram-1", "kind": "hologram", "title": "New",
                                      "state": {}}),
        d["layout"]["routes"].update({"dev/a": ["hologram-1", "chart-1"]}),
        panel(d, "chart-2").update(state={"not_known_here": 5}, title="theirs")))
    a.deliver()
    a.reopen()
    assert "hologram-1" not in a.shown() and a.shown()["chart-2"] == "theirs"
    assert sign(a) == ""
    a.title("chart-1", "mine")
    assert sign(a) == ""
    a.restart()
    assert sign(a) == "" and "hologram-1" in a.filed()
    a.hub.colleague(titled("chart-2", "theirs again"))
    a.deliver()
    assert sign(a) == "1 value"


def test_the_sign_waits_for_a_measurement(benches):
    """And says how to see it all the same."""
    (a,) = benches("A")
    a.hub.colleague(titled("chart-2", "theirs"))
    a.deliver()
    assert sign(a) == "1 value"
    a.w._recording._open_mid = "rec"
    a.told.clear()
    a.w._deciding.changed.click()
    still(a)
    assert a.shown()["chart-2"] == "t2" and sign(a) == "1 value"
    assert [m for m in a.told if "A recording is running. The layout is shown anew when it has "
                                 "ended; to do it now, double-click it in the navigator." in m]
    a.w._recording._open_mid = None
    assert pump(a.qapp, cond=lambda: a.shown()["chart-2"] == "theirs")
    assert sign(a) == ""
