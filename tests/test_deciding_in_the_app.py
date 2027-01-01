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
import shutil
import subprocess
import time
from collections import Counter

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core import decisions, projects
from ferrodac.core.projectgit import ProjectRepo
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.core.sharedstate import Side, classify, dump, merge_file
from ferrodac.ui.decide import SETTLE_S, Actions
from ferrodac.ui.decidecards import Text
from ferrodac.ui.deciding import Deciding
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


def looked(b) -> "decisions.Lists":
    """What the chip and the window know when nothing is under way any more."""
    d = b.w._deciding
    d.look()
    assert pump(b.qapp, cond=lambda: not (d._look_timer.isActive() or d._looking)
                and d.lists is not None)
    return d.lists


def both_title(a, b, panel="chart-1", *others) -> None:
    """A and B give a chart another title, and have not heard of each other."""
    a.title(panel, f"{panel} of A")
    b.title(panel, f"{panel} of B")
    meet(a, b, *others)


def window(b):
    """The window, open, with all that is to decide."""
    d = b.w._deciding
    d.open_window()
    looked(b)
    pump(b.qapp, SETTLE_S + 0.01)               # (a click too soon after it was filled is none)
    return d.window


def card(b, title: str):
    return next(c for c in b.w._deciding.window._cards if title in c.q.title)


def click(b, title: str, text: str) -> None:
    """The choice that says ``text`` on the card about ``title``."""
    c = card(b, title)
    (n,) = [x.n for x in c.q.choices if text in x.text]
    c._rows[n][2].click()


def press(c, text: str) -> None:
    """Another button of the card ``c``."""
    next(x for x in c.buttons() if x.text() == text).click()


def still(b, secs=0.3) -> None:
    pump(b.qapp, secs)


def says(holder) -> str:
    """All that can be read on a card, a row, a window."""
    return " | ".join(t.text().replace("\u2028", " ").replace("\u00a0", " ")
                      for t in holder.findChildren(Text) if t.isVisible() and t.text())


def ask(b, rel: str, mine, theirs, mine_later=False) -> None:
    """A merge puts a question into the file ``rel``: ``mine(doc)`` was changed on this PC,
    ``theirs(doc)`` on another one, which was later (its value is in use); None for a deletion."""
    path, kind = b.project.file_path(rel), classify(rel)
    with open(path, "rb") as fh:
        raw = fh.read()

    def after(edit):
        if edit is None:
            return None
        doc = json.loads(raw)
        edit(doc)
        return dump(kind, doc)
    now = time.time()
    got = merge_file(rel, raw, after(mine), after(theirs), (
        Side(at=now - (10 if mine_later else 60), by=b.name, bench=b.name, version="1.5.0"),
        Side(at=now - 30, by="Ben", bench="CRYO-PC", version="1.5.0")))
    assert got.merged
    projects.put_file(path, got.data)
    b.w._on_project_files(PID, [rel])
    looked(b)


def panel(doc: dict, pid: str) -> dict:
    return next(p for p in doc["layout"]["panels"] if p["id"] == pid)


def titled(pid: str, text: str):
    return lambda doc: panel(doc, pid).update(title=text)


def ranged(top: float):
    return lambda doc: panel(doc, "gauge-1")["state"].update(max=top)


def dropped(pid: str):
    return lambda doc: doc["layout"].update(
        panels=[p for p in doc["layout"]["panels"] if p["id"] != pid])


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
    for d in (a.w._deciding.choose(q, 0), a.w._deciding.choose_again(q, 0),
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
