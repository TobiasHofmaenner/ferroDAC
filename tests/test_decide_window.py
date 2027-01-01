"""The window "Changes to decide" and its two signs (``ui/decide.py``), with a stand-in for
the application.

What is at stake is a click: it decides for every PC. So most of this is about what a click
hits: nothing moves or goes away under the mouse while the window is open, news wait while a
button is pressed, a card shows other values only when it is asked to, Enter decides nothing,
and a deletion asks once. The rest: every text can be read at 480 px and with a large font,
and the window comes up where the main window is.
"""

import ast
import os
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("qtpy")

from ferrodac.core.decisions import (BACK, COPY, DELETE, GONE, KEEP, WAITING,  # noqa: E402
                                     Choice, Decided, Lists, Question, Row)

pytestmark = pytest.mark.ui

ME, BEN, CARL = "You, on this PC", "Ben · CRYO-PC", "Carl · OFFICE-3"
P = "Coating run 12"


def _q(field, title, choices, *, mine=True, item="", where="Layout “Bakeout”",
       rel="layouts/Bakeout.json", v=1):
    return Question(f"{rel}:{field}:{v}", rel, {"field": field}, title, where,
                    tuple(choices), mine, item)


def _title(v=1, ben="“Chamber pressure”", mine="“Main chamber”", field="a/title", **more):
    return _q(field, "Chart “Chamber pressure” › title", [
        Choice(1, ben, BEN, "2026-12-15T10:14:40Z", True),
        Choice(0, mine, ME, "2026-12-15T10:12:03Z")], v=v, **more)


TITLE = _title()
GAUGE = _q("g", "Gauge “Load lock”", [
    Choice(1, "Keep the gauge, with the range 0 to 10", BEN, "2026-12-15T10:14:40Z", True,
           does=KEEP),
    Choice(0, "Delete the gauge", ME, "2026-12-15T10:12:03Z", does=DELETE)],
    item="the gauge “Load lock”")
PROC = _q("p", "Procedure “Pump-down” › settings", [
    Choice(1, "limit: 5e-07\nhold_min: 10", ME, "2026-12-15T10:14:40Z", True),
    Choice(0, "limit: 1e-07\nhold_min: 20", BEN, "2026-12-15T10:12:03Z")],
    where="Procedures of the project", rel="procedures/instances.json")
OTHER = _q("c", "Gauge “Chamber” › channel", [
    Choice(1, "Ion gauge · CH2", CARL, "2026-12-15T10:14:40Z", True),
    Choice(0, "Cursor “N2” of chart “RGA”", BEN, "2026-12-15T10:12:03Z", possible=False)],
    mine=False, rel="layouts/Overview.json")
UNKNOWN = _q("x", "extras/foo[3]/bar", [
    Choice(1, "1", BEN, "", True, False), Choice(0, "2", ME, "", False, False)])
COPY_ROW = Row("c1", COPY, "Bakeout log.md", "The version from CRYO-PC, 30 Dec",
               "conflicts/Bakeout log.md", "docs/Bakeout log.md", True)
GONE_ROW = Row("u1", GONE, "Chart “RGA” › title", "Layout “Overview” · yours was “RGA, hot "
               "cathode”, now it is “RGA” · today 10:05", "layouts/Overview.json")
BACK_ROW = Row("b1", BACK, "3 files", "docs/Plan.md, docs/Parts.md, reports/2026-12-29.md")
WAIT_ROW = Row("w1", WAITING, "Parts list.xlsx", "A newer version from CRYO-PC waits since "
               "09:20", "docs/Parts list.xlsx")
PCS = (("LAB-PC-2", "1.5.0", False), ("OFFICE-3", "1.4.6", True))


def _lists(*mine, pid="p1", name=P, **more):
    return Lists(pid, name, tuple(mine), **more)


EVERYTHING = _lists(TITLE, GAUGE, PROC, others=(OTHER,), gone=(GONE_ROW,), copies=(COPY_ROW,),
                    back=(BACK_ROW,), waiting=(WAIT_ROW,), pcs=PCS)


class App:
    """The application: writes nothing, remembers what it was asked."""

    def __init__(self):
        self.did, self.answer, self.meanwhile = [], None, None
        self.why, self.opens = "", 0

    def _decided(self, q, n):
        if self.meanwhile:
            self.meanwhile()
        if self.answer is not None:
            return self.answer
        c = next(c for c in q.choices if c.n == n)
        return Decided(True, f"{c.text} is in use. It goes to every PC.", chosen=n,
                       again=c.does != DELETE)

    def choose(self, q, n):
        self.did.append(("choose", q, n))
        return self._decided(q, n)

    def choose_again(self, q, n, was):
        self.did.append(("again", q, n, was))
        return self._decided(q, n)

    def keep_all(self, questions):
        self.did.append(("all", list(questions)))
        return {q.id: self._decided(q, next(c.n for c in q.choices if c.in_use))
                for q in questions}

    def open_copy(self, row):
        self.did.append(("open", row))

    def open_used(self, row):
        self.did.append(("used", row))

    def delete_copy(self, row):
        self.did.append(("delete copy", row))
        return self.why

    def keep_back(self, row):
        self.did.append(("keep back", row))
        return self.why

    def delete_back(self, row):
        self.did.append(("delete back", row))
        return self.why

    def opened(self):
        self.opens += 1

    def closed(self):
        self.did.append(("closed",))


def _pump(qapp, until=None, timeout=3.0):
    end = time.monotonic() + (timeout if until else 0.03)
    while time.monotonic() < end and not (until and until()):
        qapp.processEvents()
        time.sleep(0.002)
    if until:
        assert until()
    qapp.processEvents()


@pytest.fixture
def window(qapp, monkeypatch):
    """``window(lists)``: open, with a click doing what it says at once."""
    from ferrodac.ui import decide as D
    from ferrodac.ui._common import app_settings
    app_settings().remove(D.SIZE_KEY)
    monkeypatch.setattr(D, "SETTLE_S", 0.0)
    made = []

    def make(lists=None, *, main=None, size=None):
        w = D.DecideWindow(App(), main)
        made.append(w)
        if lists is not None:
            w.set_lists(lists)
        w.open_beside(main)
        if size:
            w.resize(*size)
        _pump(qapp)
        return w
    yield make
    for w in made:
        w.close()
        w.deleteLater()
    app_settings().remove(D.SIZE_KEY)
    _pump(qapp)


def _button(holder, text):
    from ferrodac.ui.decidecards import Button
    found = [b for b in holder.findChildren(Button) if b.text() == text and b.isVisible()]
    assert found, (text, [b.text() for b in holder.findChildren(Button) if b.isVisible()])
    return found[0]


def _says(holder):
    from ferrodac.ui.decidecards import Text
    return [t.text().replace("\u2028", "\n").replace("\u00a0", " ")
            for t in holder.findChildren(Text) if t.isVisible() and t.text()]


def _pressed(w, button, event, beside=0):
    """A mouse event at the button's middle, or that far left of it, through the window as a
    real one."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    at = button.mapTo(w, button.rect().center()) - QPoint(beside, 0)
    if event == "mouseMove":
        QTest.mouseMove(w.windowHandle(), at)
    else:
        getattr(QTest, event)(w.windowHandle(), Qt.MouseButton.LeftButton,
                              Qt.KeyboardModifier.NoModifier, at)


def _places(w):
    """Where each card, row and heading stands in the window."""
    from qtpy.QtCore import QPoint
    return [(x, x.mapTo(w, QPoint(0, 0)).y(), (x.width(), x.height()))
            for x in (*w._cards, *w._lines, *w._heads)]


def _unmoved(w, before):
    now = {x: (y, h) for x, y, h in _places(w)}
    return [(x, y, h, now.get(x)) for x, y, h in before if now.get(x) != (y, h)]


# -- what it shows -----------------------------------------------------------------------

def test_a_question_names_both_values_who_when_and_which_is_in_use(window):
    w = window(_lists(TITLE))
    assert w.windowTitle() == f"Changes to decide · {P}"
    card, = w._cards
    said = _says(card)
    assert said[:2] == ["Chart “Chamber pressure” › title", "Layout “Bakeout”"]
    day = re.escape(_clock("2026-12-15T10:14:40Z"))
    assert "“Chamber pressure”" in said and "“Main chamber”" in said
    assert any(re.fullmatch(f"Ben · CRYO-PC · {day} · in use", s) for s in said), said
    assert sum("in use" in s for s in said) == 1
    assert [b.text() for b in card.buttons()] == ["Keep this", "Use this instead"]
    assert "1 to decide" in _says(w) and any("If you do nothing" in s for s in _says(w))


def _clock(at):
    from ferrodac.ui.decidecards import when
    return when(at)


def test_the_parts_and_their_order(window):
    w = window(EVERYTHING)
    heads = [h.title.text() for h in w._heads]
    assert heads == ["3 to decide", "1 more, changed on other PCs",
                     "Changes of yours that are gone again", "Kept copies",
                     "Files that were missing and are there again",
                     "Waiting for another program"]
    said = _says(w)
    assert "OFFICE-3 (1.4.6) can still replace changes without asking. Install ferroDAC " \
           "1.5.0 there." in said
    assert not any("LAB-PC-2" in s for s in said)           # only the old one
    gone, copy, back, waiting = w._lines
    assert [b.text() for b in copy.buttons()] == ["Open this copy", "Open the one in use",
                                                  "Delete copy…"]
    assert [b.text() for b in back.buttons()] == ["Keep them", "Delete for everybody…"]
    assert gone.buttons() == waiting.buttons() == []


def test_a_value_that_is_not_there_any_more_cannot_be_chosen(window):
    w = window(_lists(others=(OTHER,)))
    card, = w._cards
    assert [b.text() for b in card.buttons()] == ["Keep this"]
    assert any(s.endswith("is not there any more") for s in _says(card))


def test_a_place_this_version_does_not_know(window):
    """Shown, nothing can be chosen, and "Keep all" leaves it alone."""
    w = window(_lists(UNKNOWN, TITLE, PROC))
    card = w._cards[0]
    assert card.buttons() == []
    assert "This needs a newer ferroDAC." in _says(card)
    assert not any("any more" in s for s in _says(card))
    _button(w, "Keep all as they are").click()
    assert w._do.did == [("all", [TITLE, PROC])]
    assert "1 to decide" in _says(w)


@pytest.mark.parametrize("lists, says", [
    (None, "Looking for changes…"), (_lists(), "Nothing to decide"),
    (Lists(), "No project is open")])
def test_nothing_to_show(window, lists, says):
    w = window(lists)
    assert says in _says(w) and not w._cards and not any("1.5.0" in s for s in _says(w))
    assert [b.text() for b in _buttons(w)] == ["Close"]


def _buttons(w):
    from ferrodac.ui.decidecards import Button
    return [b for b in w.findChildren(Button) if b.isVisible()]


def test_the_line_about_an_old_pc_stands_also_in_an_empty_window(window):
    w = window(_lists(pcs=PCS))
    assert any(s.startswith("OFFICE-3 (1.4.6) can still") for s in _says(w))
    w.set_lists(_lists(pid="p2"))
    assert not any("OFFICE-3" in s for s in _says(w))
    from ferrodac.ui.decide import _old_versions
    many = [(f"PC-{i}", "1.4.2", True) for i in range(7)]
    assert "".join(t for t, _c in _old_versions(many)) == (
        "PC-0 (1.4.2), PC-1 (1.4.2), PC-2 (1.4.2) and 4 more PCs can still replace changes "
        "without asking. Install ferroDAC 1.5.0 on them.")


def test_forty_questions(qapp, window):
    many = [_title(field=f"chart{i}/title") for i in range(40)]
    started = time.perf_counter()
    w = window(_lists(*many))
    assert time.perf_counter() - started < 5
    assert len(w._cards) == 40 and "40 to decide" in _says(w)
    assert w._scroll.verticalScrollBar().maximum() > 3000
    _button(w._cards[30], "Use this instead").click()
    assert w._do.did == [("choose", many[30], 0)]
    _button(w, "Keep all as they are").click()
    assert w._do.did[1:] == [("all", [q for q in many if q is not many[30]])]
    assert "All decided" in _says(w)


def test_names_and_values_are_plain_text(qapp, window):
    w = window(_lists(_title(mine="<b>x</b><img src=a>", field="z")))
    assert "<b>x</b><img src=a>" in _says(w)
    bold = _q("b", "Chart “<b>x</b>” › title", TITLE.choices, item="<b>x</b>")
    gauge = Question(bold.id, bold.rel, bold.entry, bold.title, bold.where,
                     GAUGE.choices, True, "the gauge “<b>x</b>”")
    w = window(_lists(gauge))
    _button(w, "Delete it…").click()
    from qtpy.QtCore import Qt
    assert w._box.textFormat() == Qt.TextFormat.PlainText
    assert w._box.text() == "Delete the gauge “<b>x</b>” on every PC?"


# -- a click -----------------------------------------------------------------------------

def test_a_click_decides_what_stands_beside_it(qapp, window):
    w = window(_lists(TITLE, GAUGE, PROC))
    before = _places(w)
    _button(w._cards[0], "Use this instead").click()
    _pump(qapp)
    assert w._do.did == [("choose", TITLE, 0)]
    assert "✓  “Main chamber” is in use. It goes to every PC." in _says(w._cards[0])
    assert [b.text() for b in w._cards[0].buttons()] == ["Choose again"]
    assert "2 to decide" in _says(w)
    assert _unmoved(w, before) == []
    assert w._cards[1].state == w._cards[2].state == "open"


def test_choosing_again(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    card = w._cards[0]
    _button(card, "Use this instead").click()
    before = _places(w)
    _button(card, "Choose again").click()
    _pump(qapp)
    # the one that is in use since then has the dot; the rows are where they were
    assert [b.text() for b in card.buttons()] == ["Use this instead", "Keep this"]
    _button(card, "Keep this").click()              # the same once more: nothing to do
    assert [d[0] for d in w._do.did] == ["choose"]
    assert "✓  “Main chamber” is in use. It goes to every PC." in _says(card)
    _button(card, "Choose again").click()
    _button(card, "Use this instead").click()
    _pump(qapp)
    assert w._do.did[1:] == [("again", TITLE, 1, 0)]    # the question as it was before the answer
    assert "✓  “Chamber pressure” is in use. It goes to every PC." in _says(card)
    assert _unmoved(w, before) == []
    assert "1 to decide" in _says(w)


def test_choosing_again_that_was_not_possible_leaves_the_first_choice(window):
    w = window(_lists(TITLE))
    card, = w._cards
    _button(card, "Use this instead").click()
    _button(card, "Choose again").click()
    w._do.answer = Decided(False, "Not done: another program has “Bakeout” open.")
    _button(card, "Use this instead").click()
    assert "Not done: another program has “Bakeout” open." in _says(card)
    assert "All decided" in _says(w)
    w._do.answer = None
    _button(card, "Choose again").click()
    _button(card, "Use this instead").click()
    assert w._do.did[-1] == ("again", TITLE, 1, 0)


def test_choosing_again_after_somebody_else_has(qapp, window):
    """There is nothing left to choose here then: no button, and the line says what stays."""
    w = window(_lists(TITLE, GAUGE))
    card = w._cards[0]
    before = _places(w)
    _button(card, "Use this instead").click()
    _button(card, "Choose again").click()
    w._do.answer = Decided(False, "This was changed after your choice.", again=False)
    _button(card, "Use this instead").click()
    _pump(qapp)
    assert "This was changed after your choice." in _says(card) and "✓" not in _says(card)
    assert card.buttons() == [] and "1 to decide" in _says(w) and _unmoved(w, before) == []


def test_a_deletion_asks_once(qapp, window):
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    w = window(_lists(GAUGE, TITLE))
    card = w._cards[0]
    _button(card, "Delete it…").click()
    assert w._box.text() == "Delete the gauge “Load lock” on every PC?" and not w._do.did
    _pump(qapp)
    QTest.keyClick(w._box, Qt.Key.Key_Return)       # Enter leaves it
    _pump(qapp)
    assert w._box is None and not w._do.did and card.state == "open"
    before = _places(w)
    _button(card, "Delete it…").click()
    next(b for b in w._box.buttons() if b.text() == "Delete").click()
    _pump(qapp)
    assert w._do.did == [("choose", GAUGE, 0)]
    assert card.buttons() == []                     # no "Choose again" after a deletion
    assert _unmoved(w, before) == []
    at = w.focusWidget()                            # Space must not decide the next question
    assert at is card.anchor, at
    assert _tabs(w, at) == ["Keep this", "Use this instead", "Close"]


def test_keeping_a_deletion_that_is_in_use_asks_nothing(window):
    """A procedure whose deletion counts: "Keep it" brings it back."""
    q = _q("i", "Procedure “Pump-down”", [
        Choice(1, "Delete the procedure", BEN, "", True, does=DELETE),
        Choice(0, "Keep the procedure", ME, "", does=KEEP)], item="the procedure “Pump-down”")
    w = window(_lists(q))
    w._do.answer = Decided(True, "The procedure “Pump-down” is there again.", chosen=0,
                           off=("Pump-down",))
    assert [b.text() for b in w._cards[0].buttons()] == ["Leave it deleted", "Keep it"]
    _button(w, "Keep it").click()
    assert "Switched off on this PC: “Pump-down”." in _says(w)
    w._do.answer = None
    _button(w, "Choose again").click()              # …and it can be deleted again, asked
    _button(w, "Delete it…").click()
    assert w._box is not None and len(w._do.did) == 1
    w = window(_lists(q))
    _button(w, "Leave it deleted").click()
    assert w._do.did == [("choose", q, 1)] and w._box is None


def test_enter_decides_nothing_and_space_does(qapp, window):
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    w = window(_lists(TITLE, GAUGE))
    assert w.focusWidget() is w._scroll             # opened: on no button
    for b in _buttons(w):
        assert not b.isDefault() and not b.autoDefault(), b.text()
        b.setFocus()
        QTest.keyClick(b, Qt.Key.Key_Return)
        QTest.keyClick(b, Qt.Key.Key_Enter)
    QTest.keyClick(w, Qt.Key.Key_Return)
    assert w._do.did == [] and w.isVisible() and w._box is None
    use = _button(w._cards[0], "Use this instead")
    use.setFocus()
    QTest.keyClick(use, Qt.Key.Key_Space)
    assert w._do.did == [("choose", TITLE, 0)]
    assert w.focusWidget().text() == "Choose again"
    QTest.keyClick(w.focusWidget(), Qt.Key.Key_Space)
    assert w.focusWidget().text() == "Keep this"    # the one in use: Space changes nothing
    QTest.keyClick(w.focusWidget(), Qt.Key.Key_Space)
    assert len(w._do.did) == 1
    QTest.keyClick(w, Qt.Key.Key_Escape)
    assert not w.isVisible() and w._do.did[-1] == ("closed",)


def test_the_tab_key_goes_from_top_to_bottom_also_after_a_choice(qapp, window):
    w = window(_lists(TITLE, GAUGE, copies=(COPY_ROW,)), size=(640, 700))
    _button(w._cards[0], "Use this instead").click()
    w.set_lists(_lists(GAUGE, PROC, copies=(COPY_ROW,)))
    _pump(qapp)
    assert _tabs(w, w._scroll) == [
        "Keep all as they are", "Choose again", "Keep it", "Delete it…", "Open this copy",
        "Open the one in use", "Delete copy…", "Keep this", "Use this instead", "Close"]


def _tabs(w, at):
    """The buttons the Tab key goes to from ``at``, until it is at the top again."""
    from qtpy.QtCore import Qt
    seen = []
    for _ in range(500):
        at = at.nextInFocusChain()
        if at is w._scroll:
            return seen
        if at.isVisible() and (at.focusPolicy() & Qt.FocusPolicy.TabFocus) and at in _buttons(w):
            seen.append(at.text())


def test_the_second_click_of_a_double_click_does_nothing(qapp, window):
    """ "Choose again" comes up where the button was, and a value's button where "Choose
    again" was."""
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    w = window(_lists(TITLE, GAUGE))
    first = _button(w._cards[0], "Keep this")
    at = first.mapTo(w, first.rect().center())

    def double():
        QTest.mouseDClick(w.windowHandle(), Qt.MouseButton.LeftButton,
                          Qt.KeyboardModifier.NoModifier, at)
        _pump(qapp)
    double()
    assert [d[0] for d in w._do.did] == ["choose"] and w._cards[0].state == "done"
    QTest.qWait(qapp.doubleClickInterval() + 20)
    double()
    assert w._cards[0].state == "again" and len(w._do.did) == 1


def test_an_answer_that_was_not_written(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    before, card = _places(w), w._cards[0]
    w._do.answer = Decided(False, "Not done: another program has “Bakeout” open.", TITLE)
    _button(card, "Use this instead").click()
    _pump(qapp)
    assert "Not done: another program has “Bakeout” open." in _says(card)
    assert "2 to decide" in _says(w) and _unmoved(w, before) == []
    w.set_lists(_lists(TITLE, GAUGE))               # nothing has changed
    w._do.answer = None
    _button(card, "Look again").click()
    _button(card, "Use this instead").click()
    assert w._do.did[-1] == ("choose", TITLE, 0) and card.state == "done"


def test_a_click_on_a_row_that_is_out_of_date(qapp, window):
    """Refused, and the card shows what is there now only when asked."""
    newer = _title(2, ben="“P main”")
    w = window(_lists(TITLE, GAUGE))
    card = w._cards[0]
    w._do.answer = Decided(False, "Somebody has just changed this. Please look again.", newer)
    _button(card, "Keep this").click()
    assert "“P main”" not in _says(card) and [b.text() for b in card.buttons()] == [
        "Look again"]
    w.set_lists(_lists(TITLE, GAUGE))               # a look from before the click
    w._do.answer = None
    _button(card, "Look again").click()
    assert "“P main”" in _says(card)
    _button(card, "Keep this").click()
    assert w._do.did[-1] == ("choose", newer, 1)


def test_the_layout_is_gone(window):
    w = window(_lists(TITLE, GAUGE))
    w._do.answer = Decided(False, "This layout is not there any more.")
    _button(w._cards[0], "Keep this").click()
    w.set_lists(_lists())
    assert "This layout is not there any more." in _says(w._cards[0])
    assert w._cards[0].buttons() == [] and "All decided" in _says(w)


def test_keep_all(qapp, window):
    w = window(_lists(TITLE))
    assert "Keep all as they are" not in [b.text() for b in _buttons(w)]
    w = window(_lists(TITLE, GAUGE, PROC, others=(OTHER,)))
    before = _places(w)
    w.set_lists(_lists(_title(2, ben="“P main”"), GAUGE, PROC, others=(OTHER,)))
    _button(w, "Keep all as they are").click()
    _pump(qapp)
    # one call; not the one whose values nobody has seen yet, and not those of the others
    assert w._do.did == [("all", [GAUGE, PROC])]
    assert "1 to decide" in _says(w) and "1 more, changed on other PCs" in _says(w)
    assert _unmoved(w, before) == []
    assert "Keep all as they are" not in [b.text() for b in _buttons(w)]
    at = w.focusWidget()
    assert at is w._scroll


# -- news while it is open ---------------------------------------------------------------

def test_news_between_press_and_release(qapp, window):
    """The click decides what stood there when the button went down, and only then the card
    says that it has changed."""
    w = window(_lists(TITLE, GAUGE))
    use = _button(w._cards[0], "Use this instead")
    _pressed(w, use, "mousePress")
    w.set_lists(_lists(_title(2, mine="“Other”"), GAUGE))
    _pump(qapp)
    assert use.isVisible() and "“Main chamber”" in _says(w._cards[0])
    w._do.answer = Decided(False, "Somebody has just changed this. Please look again.",
                           _title(2, mine="“Other”"))
    _pressed(w, use, "mouseRelease")
    _pump(qapp, lambda: w._cards[0].state == "closed")
    assert w._do.did == [("choose", TITLE, 0)]
    _pump(qapp, lambda: not w._news)                # …and the news are taken then
    _button(w._cards[0], "Look again").click()
    assert "“Other”" in _says(w._cards[0])


def test_news_while_the_mouse_is_beside_the_pressed_button(qapp, window):
    """Pressed, moved away to think about it, and back: it is still the same click."""
    w = window(_lists(TITLE, GAUGE))
    use = _button(w._cards[0], "Use this instead")
    _pressed(w, use, "mousePress")
    _pressed(w, use, "mouseMove", beside=200)
    _pump(qapp)
    assert not use.isDown()
    w.set_lists(_lists(GAUGE))
    _pump(qapp)
    assert use.isVisible() and w._cards[0].state == "open"
    _pressed(w, use, "mouseMove")
    _pressed(w, use, "mouseRelease")
    _pump(qapp, lambda: not w._news)
    assert w._do.did == [("choose", TITLE, 0)]


def test_news_while_space_is_down(qapp, window):
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    w = window(_lists(TITLE, GAUGE))
    use = _button(w._cards[0], "Use this instead")
    use.setFocus()
    QTest.keyPress(use, Qt.Key.Key_Space)
    w.set_lists(_lists(GAUGE))
    _pump(qapp)
    assert use.isVisible()
    QTest.keyRelease(use, Qt.Key.Key_Space)
    assert w._do.did == [("choose", TITLE, 0)]
    _pump(qapp, lambda: not w._news)
    assert w._cards[0].state == "done"              # decided here, as far as the card knows


def test_lists_that_come_from_within_a_click(qapp, window):
    """The application may look at the folder before it answers."""
    w = window(_lists(TITLE, GAUGE))
    states = []

    def look():
        w.set_lists(_lists(GAUGE))
        states.append(w._cards[0].state)
    w._do.meanwhile = look
    _button(w._cards[0], "Use this instead").click()
    assert states == ["open"]                       # the card waits for its answer first
    _pump(qapp, lambda: not w._news)
    assert w._cards[0].state == "done"
    assert "✓  “Main chamber” is in use. It goes to every PC." in _says(w._cards[0])


def test_decided_elsewhere_says_so_in_its_place(qapp, window):
    w = window(EVERYTHING)
    before = _places(w)
    w.set_lists(_lists(PROC), {TITLE.id: "✓  Anna · LAB-PC-2 has chosen “Main chamber”.",
                               GAUGE.id: "The gauge “Load lock” is not there any more."})
    _pump(qapp)
    assert _unmoved(w, before) == []
    title, gauge, proc, other = w._cards
    assert "✓  Anna · LAB-PC-2 has chosen “Main chamber”." in _says(title)
    assert "The gauge “Load lock” is not there any more." in _says(gauge)
    assert "✓" not in _says(gauge) and "✓  Decided meanwhile." in _says(other)
    assert title.buttons() == gauge.buttons() == other.buttons() == []
    assert proc.state == "open" and "1 to decide" in _says(w)
    gone, copy, back, waiting = w._lines
    assert "This copy is not there any more." in _says(copy)
    assert not any(line.buttons() for line in w._lines)
    w.close()                                       # closing tidies up
    w.open_beside()
    _pump(qapp)
    assert [c.q for c in w._cards] == [PROC] and not w._lines


def test_changed_elsewhere_waits_until_it_is_looked_at(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    before, card = _places(w), w._cards[0]
    newer = _title(2, ben="“P main”")
    w.set_lists(_lists(newer, GAUGE))
    _pump(qapp)
    assert "Somebody has just changed this. Please look again." in _says(card)
    assert "“P main”" not in _says(card) and "2 to decide" in _says(w)
    assert _unmoved(w, before) == []
    _button(card, "Look again").click()
    assert "“P main”" in _says(card) and not w._do.did
    _button(card, "Keep this").click()
    assert w._do.did == [("choose", newer, 1)]


def test_changed_by_the_person_at_this_pc(window):
    w = window(_lists(TITLE))
    w.set_lists(_lists(_title(2, mine="“Mine now”")))
    assert "You have changed this since. Please choose again." in _says(w)


def test_an_older_look_does_not_open_a_decided_card_again(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    _button(w._cards[0], "Use this instead").click()
    w.set_lists(_lists(TITLE, GAUGE))               # was under way when the click came
    assert w._cards[0].state == "done" and "1 to decide" in _says(w)
    w.set_lists(_lists(GAUGE))
    assert [b.text() for b in w._cards[0].buttons()] == ["Choose again"]
    # …but two people who chose differently are asked anew
    w.set_lists(_lists(_title(3, ben="“P main”"), GAUGE))
    assert "Somebody has just changed this. Please look again." in _says(w._cards[0])
    assert "2 to decide" in _says(w)
    _button(w._cards[0], "Look again").click()
    assert [b.text() for b in w._cards[0].buttons()] == ["Keep this", "Use this instead"]


def test_names_follow_without_moving_anything(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    before = _places(w)
    renamed = Question(TITLE.id, TITLE.rel, TITLE.entry, "Chart “Load lock” › title",
                       TITLE.where, TITLE.choices, True)
    w.set_lists(_lists(renamed, GAUGE))
    _pump(qapp)
    assert "Chart “Load lock” › title" in _says(w._cards[0])
    long = Question(TITLE.id, TITLE.rel, TITLE.entry, "Chart “" + "very " * 60 + "” › title",
                    TITLE.where, TITLE.choices, True)
    w.set_lists(_lists(long, GAUGE))                # needs more lines: when it is opened again
    _pump(qapp)
    assert "Chart “Load lock” › title" in _says(w._cards[0]) and _unmoved(w, before) == []
    gone = Question(TITLE.id, TITLE.rel, TITLE.entry, TITLE.title, TITLE.where,
                    (TITLE.choices[0], Choice(0, "“Main chamber”", ME,
                                              "2026-12-15T10:12:03Z", possible=False)), True)
    w.set_lists(_lists(gone, GAUGE))
    _pump(qapp)
    assert [b.text() for b in w._cards[0].buttons()] == ["Keep this"]
    assert _unmoved(w, before) == []


def test_what_is_new_comes_at_the_end(qapp, window):
    w = window(_lists(TITLE, GAUGE, others=(OTHER,), copies=(COPY_ROW,)), size=(640, 400))
    w._scroll.verticalScrollBar().setValue(60)
    _pump(qapp)
    before = _places(w)
    new = _title(field="new/title")
    w.set_lists(_lists(new, TITLE, GAUGE, others=(OTHER,), copies=(COPY_ROW,),
                       waiting=(WAIT_ROW,), pcs=PCS))
    _pump(qapp)
    assert _unmoved(w, before) == []
    assert w._cards[-1].q == new and "3 to decide" in _says(w)
    assert [h.title.text() for h in w._heads][-2:] == ["New since you opened this window",
                                                       "Waiting for another program"]
    _button(w, "Keep all as they are").click()      # the heading counts it, so it is meant too
    assert w._do.did == [("all", [TITLE, GAUGE, new])]


def test_new_ones_that_need_the_scroll_bar_move_nothing(qapp, window):
    """Were the bar to take its room from the cards then, all their lines would break anew."""
    w = window(_lists(TITLE), size=(640, 400))
    assert w._scroll.verticalScrollBar().maximum() == 0
    before = _places(w)
    w.set_lists(_lists(TITLE, *(_title(field=f"new{i}") for i in range(5))))
    _pump(qapp)
    assert w._scroll.verticalScrollBar().maximum() > 0 and _unmoved(w, before) == []


def test_the_first_question_in_a_window_with_only_copies(window):
    w = window(_lists(copies=(COPY_ROW,)))
    assert not any("If you do nothing" in s for s in _says(w))
    w.set_lists(_lists(TITLE, copies=(COPY_ROW,)))
    assert [h.title.text() for h in w._heads] == ["Kept copies", "1 to decide"]
    assert any("If you do nothing" in s for s in _says(w))


def test_a_click_just_after_it_was_filled_anew_does_nothing(qapp, window, monkeypatch):
    """It was aimed at what stood there before: "Close" of the empty window."""
    from ferrodac.ui import decide as D
    w = window(_lists())
    monkeypatch.setattr(D, "SETTLE_S", 30.0)
    w.set_lists(_lists(TITLE, GAUGE, copies=(COPY_ROW,)))
    _pump(qapp)
    _button(w, "Use this instead").click()
    _button(w, "Keep all as they are").click()
    _button(w, "Open this copy").click()
    assert w._do.did == []
    monkeypatch.setattr(D, "SETTLE_S", 0.0)
    _button(w, "Use this instead").click()
    assert w._do.did == [("choose", TITLE, 0)]


def test_another_project_while_it_is_open(qapp, window):
    w = window(_lists(TITLE, GAUGE))
    _button(w, "Delete it…").click()
    box = w._box
    w.show_looking("p2", "Other run")
    _pump(qapp)
    assert w._box is None and not box.isVisible()       # no question of the old one is left
    assert "Looking for changes…" in _says(w) and not w._cards and w.pid == "p2"
    assert w.windowTitle() == "Changes to decide · Other run"
    w.set_lists(_lists(PROC, pid="p2", name="Other run"))
    assert [c.q for c in w._cards] == [PROC]
    w.set_lists(Lists())                                # …and then none
    assert "No project is open" in _says(w) and w.windowTitle() == "Changes to decide"
    assert w._do.did == []


def test_a_click_in_the_moment_of_a_switch(qapp, window):
    """The application refuses it (another project is open); the card is gone by then."""
    w = window(_lists(TITLE, GAUGE))
    w._do.meanwhile = lambda: w.set_lists(_lists(PROC, pid="p2"))
    w._do.answer = Decided(False, "Another project is open.")
    _button(w, "Use this instead").click()
    _pump(qapp, lambda: not w._news)
    assert [c.q for c in w._cards] == [PROC] and w._cards[0].state == "open"


def test_what_this_screen_shows_only_after_a_recording(qapp, window):
    line = "This screen shows it when the recording has ended."
    w = window(_lists(TITLE, GAUGE), size=(480, 500))
    _button(w._cards[0], "Use this instead").click()
    _pump(qapp)
    before = _places(w)
    w.set_waiting({TITLE.id: line})
    _pump(qapp)
    assert line in _says(w._cards[0]) and line not in _says(w._cards[1])
    assert _unmoved(w, before) == [] and _cut(w) == []
    _button(w._cards[0], "Choose again").click()
    assert line not in _says(w)
    _button(w._cards[0], "Keep this").click()
    assert line in _says(w._cards[0])
    w.set_waiting({})
    _pump(qapp)
    assert line not in _says(w) and _unmoved(w, before) == []


def test_nobody_is_told_while_it_is_closed(qapp, window):
    w = window(_lists(TITLE))
    w.close()
    w.set_lists(_lists(GAUGE))
    _pump(qapp)
    assert not w.isVisible()
    w.open_beside()
    assert [c.q for c in w._cards] == [GAUGE]


def test_the_application_is_told_when_it_is_opened_and_gets_the_focus(qapp, window):
    from qtpy.QtCore import QEvent
    w = window(_lists(TITLE))
    n = w._do.opens
    assert n >= 1
    w.activateWindow()
    _pump(qapp)
    if w.isActiveWindow():
        n = w._do.opens
        qapp.sendEvent(w, QEvent(QEvent.Type.ActivationChange))
        assert w._do.opens == n + 1


# -- rows --------------------------------------------------------------------------------

def test_copies_and_files_that_are_there_again(qapp, window):
    w = window(EVERYTHING)
    before = _places(w)
    _gone, copy, back, _waiting = w._lines
    _button(copy, "Open this copy").click()
    _button(copy, "Open the one in use").click()
    assert w._do.did == [("open", COPY_ROW), ("used", COPY_ROW)]
    w._do.did.clear()
    _button(copy, "Delete copy…").click()
    assert w._box.text().startswith("Delete the copy of “Bakeout log.md” for everybody?")
    w._box.reject()
    assert w._do.did == [] and w._box is None
    w._do.why = "Not done: another program has it open."
    _button(copy, "Delete copy…").click()
    next(b for b in w._box.buttons() if b.text() == "Delete").click()
    assert w._do.why in _says(copy) and len(copy.buttons()) == 3
    w._do.why = ""
    _button(copy, "Delete copy…").click()
    next(b for b in w._box.buttons() if b.text() == "Delete").click()
    assert "✓  Deleted, for everybody." in _says(copy) and copy.buttons() == []
    assert w._do.did == [("delete copy", COPY_ROW)] * 2
    _button(back, "Delete for everybody…").click()
    assert "docs/Plan.md" in w._box.text()
    w._box.reject()
    _button(back, "Keep them").click()
    assert w._do.did[-1] == ("keep back", BACK_ROW)
    assert "✓  They stay in the project." in _says(back)
    _pump(qapp)
    assert _unmoved(w, before) == []


def test_more_files_than_the_row_names(qapp, window):
    """A click is about the files that stand there. More of them: it shows them first."""
    w = window(_lists(back=(BACK_ROW,), copies=(COPY_ROW,)), size=(480, 500))
    line = w._lines[1]
    before = _places(w)
    same = Row("b2", BACK, "4 files", BACK_ROW.sub + ", a")
    w.set_lists(_lists(back=(same,), copies=(COPY_ROW,)))
    _pump(qapp)
    assert "4 files" in _says(line) and _unmoved(w, before) == []
    many = Row("b3", BACK, "60 files", ", ".join(f"docs/Plan {i}.md" for i in range(60)))
    w.set_lists(_lists(back=(many,), copies=(COPY_ROW,)))
    _pump(qapp)
    assert "4 files" in _says(line) and _unmoved(w, before) == []
    _button(line, "Keep them").click()
    _pump(qapp)
    assert w._do.did == [] and "60 files" in _says(line) and _cut(w) == []
    _button(line, "Keep them").click()
    assert w._do.did == [("keep back", many)]


def test_a_copy_whose_document_is_gone(window):
    row = Row("c2", COPY, "Plan.md", "The version from CRYO-PC", "conflicts/Plan.md")
    w = window(_lists(copies=(row,)))
    assert [b.text() for b in w._lines[0].buttons()] == ["Open this copy", "Delete copy…"]


# -- it can be read ------------------------------------------------------------------------

LONG_NAME = "Very long name " * 14
LONG_VALUE = "\n".join(f"key_{i}: {i}" for i in range(30))
PATH = "/data/" + "x1" * 150
LONG = _q("l", f"Chart “{LONG_NAME}” › title", [
    Choice(1, LONG_VALUE, "Ben " * 30 + "· CRYO-PC", "2026-12-15T10:14:40Z", True),
    Choice(0, PATH, ME, "2025-12-15T10:12:03Z")], where="Layout “" + "B" * 120 + "”")
LONG_ROWS = dict(
    copies=(Row("c", COPY, "a_very_long_file_name_" * 5 + ".md", "The version from CRYO-PC",
                "conflicts/a", "docs/a"), COPY_ROW),
    back=(BACK_ROW,), gone=(GONE_ROW,), waiting=(WAIT_ROW,))


def _cut(w):
    """Every text and button of the window that does not show whole."""
    from qtpy.QtCore import QPoint, QRect
    from ferrodac.ui.decidecards import Button, Text
    out = []
    for t in w.findChildren(Text):
        lay = t.laid(t.width())[0]
        if t.isVisible() and t.text() not in ("●", "○") and any(
                lay.lineAt(i).naturalTextWidth() > t.width() for i in range(lay.lineCount())):
            out.append(("too wide", t.text()[:40], t.size()))
        if t.isVisible() and t.text() and (
                t.height() < t.heightForWidth(t.width())
                or t.width() < 3 * t.line_height()):
            # (the dot before a value is as wide as it is)
            if t.text() not in ("●", "○"):
                out.append((t.text()[:40], t.size(), t.heightForWidth(t.width())))
    for b in w.findChildren(Button):
        if b.isVisible() and (b.width() < b.sizeHint().width()
                              or b.height() < b.sizeHint().height()):
            out.append((b.text(), b.size(), b.sizeHint()))
    body = w._scroll.widget()
    if body.width() > w._scroll.viewport().width():
        out.append(("the content is wider than the window", body.width()))
    for x in (*w.findChildren(Text), *w.findChildren(Button)):
        p = x.parentWidget()
        if x.isVisible() and not p.rect().contains(QRect(x.pos(), x.size())):
            out.append(("outside", x.text()[:40], x.geometry(), p.size()))
    # …and no two stand on each other in a card or row
    for holder in (*w._cards, *w._lines):
        parts = [x for x in (*holder.findChildren(Text), *holder.findChildren(Button))
                 if x.isVisible() and x.text() and not isinstance(x.parentWidget(), Text)]
        rects = [(x, QRect(x.mapTo(holder, QPoint(0, 0)), x.size())) for x in parts]
        out += [("overlap", a.text()[:20], b.text()[:20]) for i, (a, ra) in enumerate(rects)
                for b, rb in rects[i + 1:] if ra.intersects(rb)]
    return out


@pytest.mark.parametrize("width", [480, 640, 1100])
def test_nothing_is_cut_at_any_width(qapp, window, width):
    w = window(_lists(LONG, TITLE, GAUGE, PROC, UNKNOWN, others=(OTHER,), pcs=PCS,
                      **LONG_ROWS), size=(width, 700))
    assert w.width() == width and _cut(w) == []
    _button(w._cards[1], "Use this instead").click()
    w.set_lists(_lists(pcs=PCS))
    _pump(qapp)
    assert _cut(w) == []


def test_nothing_is_cut_with_a_large_font(qapp, window):
    from qtpy.QtGui import QFont
    old = QFont(qapp.font())
    big = QFont(old)
    big.setPixelSize(20)
    try:
        qapp.setFont(big)
        w = window(_lists(LONG, TITLE, GAUGE, others=(OTHER,), pcs=PCS, **LONG_ROWS),
                   size=(480, 700))
        assert w._cards[0]._title.text_font().pixelSize() == 21
        assert _cut(w) == []
    finally:
        qapp.setFont(old)


def test_narrow_the_buttons_go_below_the_text(qapp, window):
    w = window(_lists(copies=LONG_ROWS["copies"]), size=(480, 500))
    long = w._lines[0]
    first = long.buttons()[0]
    assert first.y() > long._sub.geometry().bottom()
    w.resize(1400, 500)
    _pump(qapp)
    assert first.y() < long._sub.geometry().bottom() and _cut(w) == []


def test_a_long_value_is_shown_when_asked(qapp, window):
    w = window(_lists(LONG, TITLE))
    card = w._cards[0]
    value = card._rows[1][3]
    assert value.laid(value.width())[2] == 4        # four lines, then "Show all"
    high = card.height()
    value.more.click()
    _pump(qapp)
    assert value.laid(value.width())[2] == 30 and not value.more.isVisible()
    assert card.height() > high and _cut(w) == [] and w._do.did == []
    assert w._cards[1]._rows[1][3].more.isHidden()  # a short one has no such button
    # one line more than four takes no more room than the button
    w = window(_lists(_title(mine="a\nb\nc\nd\ne")))
    assert w._cards[0]._rows[0][3].more.isHidden()


def test_the_line_after_a_choice_of_a_long_value_says_what_became_of_it(window):
    w = window(_lists(LONG))
    before = w._cards[0].height()
    _button(w, "Use this instead").click()
    said = next(s for s in _says(w) if s.startswith("✓"))
    assert said.startswith("✓  /data/x1x1") and said.endswith("It goes to every PC.")
    assert w._cards[0].height() == before


@pytest.mark.parametrize("text, lines", [
    ("", 1), ("one", 1), ("one\ntwo", 2), ("one\r\ntwo", 2), ("a\x00b\x1bc", 1)])
def test_text_lines(qapp, text, lines):
    from ferrodac.ui.decidecards import Text
    t = Text(text)
    assert t.heightForWidth(400) == t.laid(400)[2] * t.heightForWidth(4000) / lines
    assert "\x00" not in t.text()
    t.deleteLater()


def test_text_with_characters_outside_the_basic_plane(qapp):
    """Qt counts them twice: what is cut off and the colours must stay whole."""
    from ferrodac.ui.decidecards import Text
    t = Text("😀" * 400, lines=2)
    lay, _h, n, cut = t.laid(200)
    assert cut and n == 2 and lay.text().endswith("…")
    assert set(lay.text()) <= {"😀", "…", " "}
    t = Text([("😀 a ", ""), ("in use", "#4dabf7")])
    piece, = t.laid(400)[0].formats()
    assert (piece.start, piece.length) == (5, 6)


# -- its place and size --------------------------------------------------------------------

@pytest.fixture
def main(qapp):
    from qtpy.QtWidgets import QWidget
    w = QWidget()
    w.setGeometry(20, 20, 740, 560)
    w.show()
    _pump(qapp)
    yield w
    w.close()
    w.deleteLater()


def _on_screen(w):
    return w.screen().availableGeometry().contains(w.frameGeometry())


def test_it_opens_at_the_right_edge_of_the_main_window(window, main):
    w = window(_lists(TITLE), main=main, size=None)
    assert _on_screen(w)
    assert 0 < main.geometry().right() - w.frameGeometry().right() < 20
    assert w.y() > main.y() + 50


@pytest.mark.parametrize("at", [(-300, 20), (600, 400), (-690, -400)])
def test_it_opens_on_the_screen_wherever_the_main_window_is(qapp, window, main, at):
    main.move(*at)
    _pump(qapp)
    w = window(EVERYTHING, main=main)
    assert _on_screen(w), (w.frameGeometry(), w.screen().availableGeometry())


def test_it_remembers_the_size_it_was_given(qapp, window, main):
    from ferrodac.ui import decide as D
    from ferrodac.ui._common import app_settings
    w = window(EVERYTHING, main=main)
    w.close()
    assert app_settings().value(D.SIZE_KEY) is None     # nobody has given it one
    w = window(EVERYTHING, main=main, size=(700, 500))
    w.close()
    w = window(_lists(TITLE), main=main)
    assert (w.width(), w.height()) == (700, 500)
    w.close()
    app_settings().setValue(D.SIZE_KEY, "9000x9000")    # from a larger screen
    w = window(_lists(TITLE), main=main)
    assert _on_screen(w)
    w.close()
    assert app_settings().value(D.SIZE_KEY) == "9000x9000"
    for odd in ("x", "0x0", "axb", "1x2x3"):
        app_settings().setValue(D.SIZE_KEY, odd)
        w = window(_lists(TITLE), main=main)
        assert w.width() >= 480
        w.close()


def test_closed_while_maximised(qapp, window, main):
    from ferrodac.ui import decide as D
    from ferrodac.ui._common import app_settings
    w = window(_lists(TITLE), main=main)
    w.showMaximized()
    _pump(qapp)
    w.close()
    assert app_settings().value(D.SIZE_KEY) is None
    w.open_beside(main)
    _pump(qapp)
    assert not w.isMaximized() and w.width() == D.SIZE.width()


def test_opened_twice_it_stays_where_it_is(qapp, window, main):
    w = window(_lists(TITLE, GAUGE), main=main)
    _button(w, "Use this instead").click()
    w.move(5, 30)
    at = w.pos()
    w.open_beside(main)
    _pump(qapp)
    assert w.pos() == at and w._cards[0].state == "done"


# -- words ---------------------------------------------------------------------------------

NOT_SAID = re.compile(r"\b(conflict|merge|commit|base|record|sync)(s|ed|d|ted)?\b", re.I)


def test_words_that_are_in_no_text():
    """Every text in the code of the window, apart from docstrings and names of settings."""
    from ferrodac.ui import decide, decidecards
    found = []
    for module in (decide, decidecards):
        with open(module.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body
                and isinstance(n.body[0], ast.Expr)}
        found += [(os.path.basename(module.__file__), n.lineno, n.value)
                  for n in ast.walk(tree) if isinstance(n, ast.Constant)
                  and isinstance(n.value, str) and id(n) not in docs
                  and NOT_SAID.search(n.value)]
    assert found == []


@pytest.mark.parametrize("ago, says", [(0, "today 09:14"), (1, "yesterday 09:14")])
def test_when_near(ago, says):
    from ferrodac.ui.decidecards import when
    now = datetime(2026, 12, 30, 18, 0)
    t = (now - timedelta(days=ago)).replace(hour=9, minute=14).astimezone(timezone.utc)
    assert when(t.strftime("%Y-%m-%dT%H:%M:%SZ"), now) == says
    assert when(t.isoformat(), now) == says
    assert when(t.replace(tzinfo=None).isoformat(), now) == says        # UTC without a word


def test_when_far():
    from ferrodac.ui.decidecards import when
    now = datetime(2027, 1, 1, 0, 30)

    def utc(*a):
        return datetime(*a).astimezone(timezone.utc).isoformat()
    assert when(utc(2026, 12, 31, 23, 59), now) == "yesterday 23:59"
    assert when(utc(2026, 12, 30, 15, 21), now) == "30 Dec 2026 15:21"
    assert when(utc(2027, 3, 4, 5, 6), now) == "4 Mar 05:06"            # a clock that is ahead
    assert when("", now) == when("soon", now) == when(None, now) == ""


# -- the signs -------------------------------------------------------------------------------

def test_the_chip(qapp):
    from ferrodac.ui.decide import DecideChip
    chip = DecideChip()
    clicks = []
    chip.clicked.connect(lambda: clicks.append(1))
    for lists, text in (
            (None, ""), (Lists(), ""), (_lists(), ""),
            (_lists(TITLE, GAUGE, PROC), "3 to decide"), (_lists(TITLE), "1 to decide"),
            (_lists(others=(OTHER,), gone=(GONE_ROW,), waiting=(WAIT_ROW,), pcs=PCS), ""),
            (_lists(copies=(COPY_ROW,)), "Look at changes"),
            (_lists(copies=(Row("c", COPY, "Plan.md"),)), ""),
            (_lists(back=(BACK_ROW,)), "Look at changes"),
            (_lists(TITLE, back=(BACK_ROW,)), "1 to decide")):
        chip.show_lists(lists)
        assert (chip.text(), chip.isHidden()) == (text, not text)
        assert bool(chip.toolTip()) == bool(text)
    assert "If you do nothing, nothing is lost." in chip.toolTip()
    chip.click()
    assert clicks == [1]
    chip.close()
    chip.deleteLater()


def test_the_sign_that_the_layout_has_changed(qapp):
    from ferrodac.ui.decide import ChangedChip
    sign = ChangedChip()
    assert sign.isHidden()
    sign.show_changes("2 values and 1 new chart by colleagues.")
    assert sign.text() == "Changed since you opened it · Show" and not sign.isHidden()
    assert sign.toolTip() == ("2 values and 1 new chart by colleagues. Your own changes are "
                              "saved.\nShow opens the layout as it is now.")
    sign.show_changes("")
    assert sign.isHidden()
    sign.deleteLater()
