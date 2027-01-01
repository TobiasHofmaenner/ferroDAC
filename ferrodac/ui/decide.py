"""The window "Changes to decide", and the two signs in the status bar that lead there.

The window shows the rows of ``core/decisions.py`` and passes every click to an ``Actions``. It
reads and writes no file itself and never decides anything by itself. Its parts are in
``ui/decidecards.py``.

New lists may come at any time. While the window is open nothing in it moves or goes away:
what is decided elsewhere says so in its place, what is new comes at the end. Closing it tidies
up. And news wait while a button is pressed, so that a click hits what it was aimed at.
"""

from __future__ import annotations

import time
from typing import Callable, Protocol

from qtpy.QtCore import QEvent, QRect, QSize, Qt, QTimer
from qtpy.QtWidgets import (QApplication, QDialog, QHBoxLayout, QMessageBox, QScrollArea,
                            QScrollBar, QSizePolicy, QStyle, QToolButton, QVBoxLayout, QWidget)

from ..core.decisions import (BACK, COPY, DELETE, GONE, WAITING, Decided, Lists, Question,
                              Row)
from ._common import app_settings
from .decidecards import (AMBER, BLUE, BLUE_HOVER, FAINT, GREY, Button, Card, Line, Text,
                          in_one_line, place)
from .windowfit import SETTLE_POLL_MS, SETTLE_POLLS, fit_rect


class Actions(Protocol):
    """What the window asks the application to do (``MainWindow``; a stand-in in tests). All of
    it is called on the GUI thread and returns at once. After anything that changed a file the
    application looks at the folder again and hands the window new ``Lists``."""

    def choose(self, q: Question, n: int) -> Decided: ...
    def choose_again(self, q: Question, n: int, was: int) -> Decided:
        """Another choice for a question that was answered in this window. ``q``: as it was
        before the answer, ``was``: the number of what was chosen then."""
        ...
    def keep_all(self, questions: "list[Question]") -> "dict[str, Decided]":
        """Everything stays as it is now: one write per file. By the id of the question."""
        ...
    def open_copy(self, row: Row) -> None: ...
    def open_used(self, row: Row) -> None: ...
    def delete_copy(self, row: Row) -> "str":
        """For everybody. "" or why it was not done."""
        ...
    def keep_back(self, row: Row) -> "str":
        """The files of ``row`` stay. "" or why it was not done: other files than the row
        names may be there by now (its ``id`` says so)."""
        ...
    def delete_back(self, row: Row) -> "str":
        """The files of ``row`` are deleted for everybody. "" or why it was not done."""
        ...
    def opened(self) -> None:
        """The window was opened or got the focus: what was typed is saved first. May come
        twice for one opening."""
        ...
    def closed(self) -> None: ...


INTRO = ("Two people changed the same thing. The blue one is in use. If you do nothing, it "
         "stays and nothing is lost. What you choose goes to every PC.")
NOTHING = ("Nothing to decide",
           "When two people change the same thing, both versions are kept and shown here.")
NO_PROJECT = ("No project is open", "Changes to decide belong to a project.")
LOOKING = ("Looking for changes…", "")
KEEP_ALL = "Keep all as they are"
KEEP_ALL_TIP = "Closes all questions. What is in use now stays."
LATER = "New since you opened this window"
ALL_DECIDED = "All decided"
MINE, OTHERS = "mine", "others"                 # the kinds of a part, beside those of a ``Row``
HEADS = {
    GONE: ("Changes of yours that are gone again", "Somebody has chosen or set the earlier "
           "value, or a PC with an older ferroDAC has replaced yours."),
    COPY: ("Kept copies", "Changed on two PCs. The project uses one version, the other one is "
           "kept here."),
    BACK: ("Files that were missing and are there again",
           "Nobody had deleted them in ferroDAC."),
    WAITING: ("Waiting for another program", "Open in another program, so the new version "
              "cannot be written yet. Close it there.")}
OPEN_COPY, OPEN_USED, DROP_COPY = "Open this copy", "Open the one in use", "Delete copy…"
KEEP_BACK, DROP_BACK = "Keep them", "Delete for everybody…"

SIZE_KEY = "decide/size"        # "640x700"; only what the person has set
SIZE, LEAST = QSize(640, 700), QSize(480, 260)
EDGE, BELOW_TOP = 12, 62        # from the main window's right edge; below its menu and tools
LATER_MS = 50                   # how often to ask whether the button is let go
#: Filled anew while it is open (another project, the first question in an empty window), a
#: click that soon after was aimed at what stood there before: it does nothing.
SETTLE_S = 0.6

QSS = f"""
QFrame#card {{ background:#171c26; border:1px solid #263042; border-radius:8px; }}
QScrollArea, QWidget#body {{ background:transparent; border:none; }}
QPushButton {{ padding:4px 10px; }}
QPushButton:focus {{ border-color:{BLUE}; }}
"""


# -- the signs in the status bar --------------------------------------------------------
class _Chip(QToolButton):
    """Like the arrangement chip: a flat blue text, hidden while there is nothing to say."""

    def __init__(self, name: str, parent: "QWidget | None" = None):
        super().__init__(parent)
        self.setObjectName(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"QToolButton {{ color:{BLUE}; font-size:11px; font-weight:bold;"
            " border:none; padding:0 6px; background:transparent; }"
            f" QToolButton:hover {{ color:{BLUE_HOVER}; background:transparent; }}"
            " QToolButton:focus { text-decoration:underline; }")
        self.hide()

    def say(self, text: str, tip: str = "") -> None:
        self.setText(text)
        self.setToolTip(tip)
        self.setVisible(bool(text))


def chip_texts(lists: "Lists | None") -> "tuple[str, str]":
    """What the chip and its tooltip say, ("", "") for no chip."""
    if lists is None:
        return "", ""
    if n := lists.count:
        often = f", {n} times" if n > 1 else ""
        return f"{n} to decide", (f"Two people changed the same thing{often}. If you do "
                                  "nothing, nothing is lost.\nClick to choose.")
    if lists.look:
        new = sum(r.new for r in lists.copies)
        what = []
        if new:
            what.append("A copy of a document was kept." if new == 1
                        else f"{new} copies of documents were kept.")
        if lists.back:
            what.append("Files that were missing are there again.")
        return "Look at changes", " ".join(what) + "\nClick to look."
    return "", ""


class DecideChip(_Chip):
    """"3 to decide", or "Look at changes" when there is only something to know of. ``clicked``
    opens the window."""

    def __init__(self, parent: "QWidget | None" = None):
        super().__init__("DecideChip", parent)

    def show_lists(self, lists: "Lists | None") -> None:
        """``None``: no project, or nothing is known yet."""
        self.say(*chip_texts(lists))


class ChangedChip(_Chip):
    """The layout in the project is newer than the one on this screen. ``clicked`` shows it."""
    TEXT = "Changed since you opened it · Show"

    def __init__(self, parent: "QWidget | None" = None):
        super().__init__("ChangedChip", parent)

    def show_changes(self, what: str) -> None:
        """``what`` has changed, "2 values and 1 new chart by colleagues"; "" for nothing."""
        what = what.strip().rstrip(".")
        self.say(self.TEXT if what else "", f"{what}. Your own changes are saved.\nShow opens "
                 "the layout as it is now." if what else "")


# -- the window ---------------------------------------------------------------------------
class _Bar(QScrollBar):
    """Always has its room, also when there is nothing to scroll and nothing is seen of it:
    when it came with a new card, all lines would break anew."""

    def paintEvent(self, event) -> None:  # noqa: N802
        if self.maximum() > self.minimum():
            super().paintEvent(event)


class _Head(QWidget):
    """The heading of a part, with the one button for all of it."""

    def __init__(self, kind: str, sub: str = "", bulk: bool = False):
        super().__init__()
        self.kind = kind
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 6, 0, 0)
        box = QVBoxLayout()
        box.setSpacing(1)
        self.title = Text(bold=True)
        box.addStretch(1)                   # in the middle of the button's height
        box.addWidget(self.title)
        if sub:
            box.addWidget(Text(sub, GREY, size=-1))
        box.addStretch(1)
        row.addLayout(box, 1)
        self.all: "Button | None" = None
        if bulk:
            self.all = Button(KEEP_ALL, KEEP_ALL_TIP)
            keep_room = self.all.sizePolicy()
            keep_room.setRetainSizeWhenHidden(True)
            self.all.setSizePolicy(keep_room)
            row.addWidget(self.all, 0, Qt.AlignmentFlag.AlignBottom)


class DecideWindow(QDialog):
    """One per app, not modal, beside the main window. It shows the project of the last
    ``set_lists`` and is filled anew each time it is opened."""

    def __init__(self, actions: Actions, parent: "QWidget | None" = None):
        super().__init__(parent)
        self._do = actions
        self._lists: "Lists | None" = None      # None: nobody has looked yet
        self._looking = False
        self._shown: "str | None" = None        # the project on screen; None: fill anew
        self._news = False                      # newer lists wait for the button to be let go
        self._ended: "dict[str, str]" = {}
        self._waiting: "dict[str, str]" = {}
        self._acting = 0
        self._box: "QMessageBox | None" = None
        self._cards: "list[Card]" = []
        self._lines: "list[Line]" = []
        self._heads: "list[_Head]" = []
        self._own_size = QSize()                # the size it was opened with
        self._filled = -SETTLE_S                # when it was last filled while it was open
        self._polls = 0

        self.setModal(False)
        self.setStyleSheet(QSS)
        self.setMinimumSize(LEAST)
        root = QVBoxLayout(self)
        root.setContentsMargins(EDGE, EDGE, 0, 10)
        root.setSpacing(8)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBar(_Bar(Qt.Orientation.Vertical))
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self._scroll, 1)
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, EDGE, 0)
        foot.setSpacing(10)
        self._foot = Text("", FAINT, size=-1)
        foot.addWidget(self._foot, 1, Qt.AlignmentFlag.AlignVCenter)
        self._close_button = Button("Close")
        self._close_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._close_button.clicked.connect(self.close)
        foot.addWidget(self._close_button, 0, Qt.AlignmentFlag.AlignBottom)
        root.addLayout(foot)

        self._later = QTimer(self)
        self._later.setSingleShot(True)
        self._later.setInterval(LATER_MS)
        self._later.timeout.connect(self._take_news)
        self._frame = QTimer(self)
        self._frame.setInterval(SETTLE_POLL_MS)
        self._frame.timeout.connect(self._fit_framed)
        self.finished.connect(self._on_closed)
        self._fill()

    # -- from the application ---------------------------------------------------------------
    @property
    def pid(self) -> str:
        """The project it shows."""
        return self._lists.pid if self._lists is not None else ""

    def set_lists(self, lists: Lists, ended: "dict[str, str] | None" = None) -> None:
        """A new look at the open project; ``Lists()`` when none is open. ``ended``: how
        questions that are not in it any more came to their end, by id ("✓  Anna · LAB-PC-2 has
        chosen “Main chamber”."), where that is known."""
        self._lists, self._looking = lists, False
        self._ended.update(ended or {})
        self._news = True
        self._take_news()

    def show_looking(self, pid: str, name: str) -> None:
        """Another project was opened, and nobody has looked at it yet."""
        self._lists, self._looking = Lists(pid, name), True
        self._shown = None
        self._news = True
        self._take_news()

    def set_waiting(self, texts: "dict[str, str]") -> None:
        """A line on the cards of choices that this screen does not show yet, by the id of the
        question that was given to ``choose`` ("This screen shows it when the recording has
        ended."). A card that is not named has none."""
        self._waiting = dict(texts)
        for card in self._cards:
            card.set_waiting(self._waiting.get(card.q.id, ""))

    def open_beside(self, main: "QWidget | None" = None) -> None:
        """Open at the right edge of the main window. Open already: to the front, where it
        is."""
        if self.isVisible():
            if self.isMinimized():
                self.showNormal()
        else:
            self.setWindowState(Qt.WindowState.WindowNoState)   # (closed while maximised)
            self._fill()
            self._put_beside(main)
            self.show()
            self._scroll.setFocus()         # on no button: Space would decide
            self._polls = SETTLE_POLLS
            self._frame.start()
        self.raise_()
        self.activateWindow()
        self._do.opened()

    # -- news ---------------------------------------------------------------------------------
    def _busy(self) -> bool:
        """A click is under way, or the application is at work on one."""
        return bool(self._acting
                    or QApplication.mouseButtons() != Qt.MouseButton.NoButton
                    or any(b.isDown() for b in self.findChildren(Button)))

    def _take_news(self) -> None:
        if not self._news or not self.isVisible():
            return                          # (opening it fills it anew)
        if self._busy():
            self._later.start()
            return
        L = self._lists or Lists()
        if self._shown != L.pid or not (self._cards or self._lines):
            self._fill()
            return
        self._news = False
        asked = {place(q): q for q in (*L.mine, *L.others)}
        for card in self._cards:
            card.arrived(asked.pop(card.place, None), self._ended.get(card.q.id, ""))
        self._ended.clear()
        rows = {_same(r): r for r in _rows(L)}
        for line in self._lines:
            line.arrived(rows.pop(_same(line.row), None))
        # what is new comes below everything that is there
        self._add([q for q in L.mine if place(q) in asked],
                  [q for q in L.others if place(q) in asked],
                  [r for r in _rows(L) if _same(r) in rows])
        self._foot.set_text(_old_versions(L.old))
        self._tally()

    def _fill(self) -> None:
        """Everything anew."""
        L = self._lists or Lists()
        if self._box is not None:
            self._box.reject()
        looking = self._lists is None or self._looking
        self._news, self._shown = False, None if looking else L.pid
        self._ended.clear()
        focus = self.isAncestorOf(QApplication.focusWidget() or self)
        self._cards, self._lines, self._heads = [], [], []
        body = QWidget()
        body.setObjectName("body")
        self._v = QVBoxLayout(body)
        bar = self._scroll.verticalScrollBar().sizeHint().width()
        self._v.setContentsMargins(0, 0, max(4, EDGE + 6 - bar), 0)
        self._v.setSpacing(8)
        self.setWindowTitle("Changes to decide" + (f" · {L.name}" if L.name else ""))
        if L.mine or L.others:
            self._v.addWidget(Text(INTRO, size=1))
        self._intro = bool(L.mine or L.others)
        self._v.addStretch(1)
        if looking or not (self._intro or _rows(L)):
            title, sub = LOOKING if looking else NOTHING if L.pid else NO_PROJECT
            self._v.addWidget(Text(title, size=2, bold=True, center=True))
            self._v.addWidget(Text(sub, GREY, center=True))
            self._v.addStretch(1)
        else:
            self._add(L.mine, L.others, _rows(L))
        self._foot.set_text(_old_versions(L.old))
        old = self._scroll.takeWidget()
        self._scroll.setWidget(body)
        if old is not None:
            old.hide()
            old.deleteLater()
        self._tally()
        if self.isVisible():
            self._filled = time.monotonic()
            if focus:
                self._scroll.setFocus()
            if self._own_size == self.size() and not self._size_set():
                self._resize_to(self._wanted())

    def _add(self, mine, others, rows) -> None:
        """Cards and rows at the end, each kind under its heading."""
        for kind, questions in ((MINE, mine), (OTHERS, others)):
            for q in questions:
                self._head_of(kind)
                card = Card(q)
                card.set_waiting(self._waiting.get(q.id, ""))
                card.picked.connect(self._pick)
                card.changed.connect(self._tally)
                self._cards.append(card)
                self._append(card)
        for r in rows:
            self._head_of(r.kind)
            line = Line(r, _row_buttons(r))
            line.clicked.connect(self._row_clicked)
            self._lines.append(line)
            self._append(line)

    def _append(self, w: QWidget) -> None:
        self._v.insertWidget(self._v.count() - 1, w)        # (above the stretch)
        w.show()

    def _head_of(self, kind: str) -> None:
        """The heading for a card or row of this kind, when the last one is another's."""
        if self._heads and self._heads[-1].kind == kind:
            return
        first = not any(h.kind == kind for h in self._heads)
        sub = HEADS[kind][1] if kind in HEADS else ""
        if kind in (MINE, OTHERS) and not self._intro:
            sub, self._intro = INTRO, True      # (the window was opened without a question)
        head = _Head(kind, sub, bulk=kind == MINE and first)
        if kind in HEADS:
            head.title.set_text(HEADS[kind][0])
        elif not first:
            head.title.set_text(LATER)
        if head.all is not None:
            head.all.clicked.connect(self._keep_all)
        self._heads.append(head)
        self._append(head)

    def _tally(self) -> None:
        """The numbers in the headings, as the cards stand now."""
        mine = sum(c.to_decide and c.q.mine for c in self._cards)
        others = sum(c.to_decide and not c.q.mine for c in self._cards)
        seen = set()
        for head in self._heads:
            if head.kind in seen or head.kind in HEADS:
                continue
            seen.add(head.kind)
            if head.kind == MINE:
                head.title.set_text(f"{mine} to decide" if mine else ALL_DECIDED)
            else:
                head.title.set_text(f"{others} more, changed on other PCs" if others
                                    else "Changed on other PCs, all decided")
            if head.all is not None:
                head.all.setVisible(len(self._keepable()) > 1)
        self._tab_order()

    def _keepable(self) -> "list[Card]":
        return [c for c in self._cards if c.q.mine and c.keepable]

    def _tab_order(self) -> None:
        """As it stands on the screen: a button that came later is the last one for Qt."""
        order: "list[QWidget]" = [self._scroll]
        for i in range(self._v.count()):
            w = self._v.itemAt(i).widget()
            if isinstance(w, _Head) and w.all is not None:
                order.append(w.all)
            elif isinstance(w, (Card, Line)):
                order += [w.anchor, *w.buttons()]
        order.append(self._close_button)
        for a, b in zip(order, order[1:], strict=False):
            QWidget.setTabOrder(a, b)

    # -- clicks ---------------------------------------------------------------------------------
    def _act(self, what: Callable, *args):
        """The application at work. Lists it hands over meanwhile are taken afterwards: the
        card that was clicked has to be there for the answer."""
        self._acting += 1
        try:
            return what(*args)
        finally:
            self._acting -= 1

    def _too_soon(self) -> bool:
        return time.monotonic() - self._filled < SETTLE_S

    def _pick(self, card: Card, n: int) -> None:
        if self._too_soon():
            return
        q, again = card.q, card.state == Card.AGAIN
        c = next(c for c in q.choices if c.n == n)
        if c.does == DELETE and n != card.in_use():
            self._ask(f"Delete {in_one_line(q.item, 120) or 'it'} on every PC?",
                      lambda: self._choose(card, q, n, again))
        else:
            self._choose(card, q, n, again)

    def _choose(self, card: Card, q: Question, n: int, again: bool) -> None:
        d = self._act(self._do.choose_again, q, n, card.in_use()) if again \
            else self._act(self._do.choose, q, n)
        if card in self._cards:
            card.take(n, d)
            self._tally()
        self._later.start()                 # (news that came while the application was at it)

    def _keep_all(self) -> None:
        if self._too_soon():
            return
        cards = self._keepable()
        done = self._act(self._do.keep_all, [c.q for c in cards])
        for card in cards:
            if card in self._cards and (d := done.get(card.q.id)) is not None:
                card.take(card.in_use(), d)
        self._tally()
        self._scroll.setFocus()             # (not to one card of them all)
        self._later.start()

    def _row_clicked(self, line: Line, key: str) -> None:
        if self._too_soon() or line.catch_up():
            return
        r = line.row
        name = in_one_line(r.title, 120)
        if key == OPEN_COPY:
            self._act(self._do.open_copy, r)
        elif key == OPEN_USED:
            self._act(self._do.open_used, r)
        elif key == DROP_COPY:
            self._ask(f"Delete the copy of “{name}” for everybody?\n{in_one_line(r.sub)}",
                      lambda: self._row_act(line, self._do.delete_copy, r,
                                            "Deleted, for everybody."))
        elif key == KEEP_BACK:
            self._row_act(line, self._do.keep_back, r, "They stay in the project.")
        elif key == DROP_BACK:
            self._ask(f"Delete these files for everybody?\n{in_one_line(r.sub, 600)}",
                      lambda: self._row_act(line, self._do.delete_back, r,
                                            "Deleted, for everybody."))
        self._later.start()

    def _row_act(self, line: Line, what: Callable, r: Row, done: str) -> None:
        why = self._act(what, r)
        if line in self._lines:
            line.say(why or "✓  " + done, ended=not why)
            self._tab_order()
        self._later.start()

    def _ask(self, text: str, then: Callable) -> None:
        """Once, before something is deleted. Enter and Esc leave it."""
        if self._box is not None:
            return
        box = self._box = QMessageBox(QMessageBox.Icon.Question, "Changes to decide", "",
                                      parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)      # names are somebody's text
        box.setText(text)
        yes = box.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
        no = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(no)
        box.setEscapeButton(no)

        def answered(_result: int) -> None:
            self._box = None
            box.deleteLater()
            if box.clickedButton() is yes and self.isVisible():
                then()
        box.finished.connect(answered)
        box.open()                          # (not exec: news go on coming in)

    # -- opened, closed ------------------------------------------------------------------------
    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isVisible() \
                and self.isActiveWindow():
            for card in self._cards:
                card.refresh_times()
            self._do.opened()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            return
        super().keyPressEvent(event)        # (Esc closes)

    def _on_closed(self, _result: int = 0) -> None:
        self._frame.stop()
        if self._box is not None:
            self._box.reject()
        if self.size() != self._own_size and not self.isMaximized():
            app_settings().setValue(SIZE_KEY, f"{self.width()}x{self.height()}")
        self._shown = None
        self._do.closed()

    # -- its place on the screen ---------------------------------------------------------------
    @staticmethod
    def _size_set() -> "QSize | None":
        """The size the person has given it."""
        try:
            w, h = str(app_settings().value(SIZE_KEY, "") or "").split("x")
            size = QSize(int(w), int(h))
        except ValueError:
            return None
        return size.expandedTo(LEAST) if max(size.width(), size.height()) < 20000 else None

    def _wanted(self) -> QSize:
        """As high as what it says, up to ``SIZE``."""
        w = SIZE.width()
        self.ensurePolished()
        bar = self._scroll.verticalScrollBar().sizeHint().width()
        high = self._v.totalHeightForWidth(w - EDGE - bar)
        foot = max(self._foot.heightForWidth(w - 2 * EDGE - 10
                                             - self._close_button.sizeHint().width()),
                   self._close_button.sizeHint().height())
        return QSize(w, max(LEAST.height(), min(SIZE.height(), high + foot + EDGE + 8 + 10)))

    def _margins(self) -> "tuple[int, int, int, int]":
        """The window's frame: left, top, right, bottom. Assumed until it is there."""
        geo, frame = self.geometry(), self.frameGeometry()
        have = (geo.left() - frame.left(), geo.top() - frame.top(),
                frame.right() - geo.right(), frame.bottom() - geo.bottom())
        bar = self.style().pixelMetric(QStyle.PixelMetric.PM_TitleBarHeight)
        return have if any(have) else (5, max(bar, 28), 5, 5)

    def _resize_to(self, size: QSize) -> None:
        self._fit(QRect(self.geometry().topLeft(), size))

    def _fit(self, rect: QRect) -> None:
        screen = QApplication.screenAt(rect.center()) or self.screen()
        self.setGeometry(fit_rect(rect, screen.availableGeometry(), self._margins(), LEAST))
        self._own_size = self.size()

    def _put_beside(self, main: "QWidget | None") -> None:
        size = self._size_set() or self._wanted()
        if main is None:
            self._resize_to(size)
            return
        over = main.geometry()
        screen = QApplication.screenAt(main.frameGeometry().center()) or main.screen()
        at = QRect(over.right() + 1 - EDGE - size.width(),
                   over.top() + BELOW_TOP + self._margins()[1], size.width(), size.height())
        self.setGeometry(fit_rect(at, screen.availableGeometry(), self._margins(), LEAST))
        self._own_size = self.size()

    def _fit_framed(self) -> None:
        """On X11 the frame is known only a moment after it is shown: once more with the real
        one, if the window does not fit the screen with it."""
        self._polls -= 1
        framed = self.frameGeometry() != self.geometry()
        if framed or self._polls <= 0 or not self.isVisible():
            self._frame.stop()
        if framed and self.isVisible() and self.size() == self._own_size:
            self._fit(self.geometry())


def _rows(lists: Lists) -> "tuple[Row, ...]":
    return (*lists.gone, *lists.copies, *lists.back, *lists.waiting)


def _same(r: Row) -> tuple:
    """What a row is about, also when its text has changed."""
    return (r.kind, "" if r.kind == BACK else r.id if r.kind == GONE else r.rel or r.id)


def _row_buttons(r: Row) -> "tuple[tuple[str, str], ...]":
    keys = {COPY: (OPEN_COPY, *((OPEN_USED,) if r.of else ()), DROP_COPY),
            BACK: (KEEP_BACK, DROP_BACK)}.get(r.kind, ())
    return tuple((k, k) for k in keys)


def _old_versions(old) -> list:
    """The line about PCs that replace changes without asking, for ``Text``."""
    if not old:
        return []
    names = [f"{name} ({version})" for name, version, _old in old]
    if len(names) > 4:
        names = [*names[:3], f"{len(names) - 3} more PCs"]
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    there = "there" if len(old) == 1 else "on them"
    return [(f"{who} can still replace changes without asking.", AMBER),
            (f" Install ferroDAC 1.5.0 {there}.", "")]
