"""The parts of the window "Changes to decide" (``ui/decide.py``): a question as a card, a
row to know of, and the text they are made of.

Two rules are kept here. A button decides what stands beside it and nothing else: what came in
meanwhile closes the card with one line and is shown only when the person asks for it. And a
card keeps its height whatever becomes of it, so nothing below it moves while the window is
open.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from qtpy.QtCore import QEvent, QPointF, QRect, QSize, Qt
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtGui import (QColor, QFont, QFontInfo, QFontMetrics, QPainter, QTextCharFormat,
                        QTextLayout, QTextOption)
from qtpy.QtWidgets import (QApplication, QFrame, QGridLayout, QHBoxLayout, QPushButton, QSizePolicy,
                            QVBoxLayout, QWidget)

from ..core.decisions import (BACK, COPY, DELETE, GONE, KEEP, WAITING, Choice, Decided,
                              Question, Row)

BLUE, BLUE_HOVER = "#4dabf7", "#74c0fc"         # the chips' colour: information, no warning
TEXT, GREY, FAINT, AMBER = "#c7d0db", "#8b95a4", "#7f8a99", "#f0883e"

#: what ``Choice.who`` begins with for a value typed on this PC
YOU = "You"
GONE_VALUE = "is not there any more"
NEWER_NEEDED = "This needs a newer ferroDAC."
CHANGED = "Somebody has just changed this. Please look again."
CHANGED_HERE = "You have changed this since. Please choose again."
ENDED = "Decided meanwhile."
CHOOSE_AGAIN, LOOK_AGAIN = "Choose again", "Look again"
CHOOSE_AGAIN_TIP = ("Shows the values again. Nothing changes until you choose another one.")
LOOK_AGAIN_TIP = "Shows the values as they are now. Nothing is decided by it."
#: a row that is not there any more while the window is open
ROW_ENDED = {GONE: "This is not so any more.", COPY: "This copy is not there any more.",
             BACK: "Decided meanwhile.", WAITING: "Not waiting any more."}

VALUE_LINES = 4             # of a long value, then "Show all"
NOTE_CHARS = 190            # of the line a card closes with (it names the value, which may be long)
BUTTON_WIDTH = 118          # the least, so that the buttons of all cards stand in one column

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def when(at: str, now: "datetime | None" = None) -> str:
    """"today 09:14", "yesterday 17:40", "30 Dec 15:21", and with the year when it is not this
    one. Local time; "" when nobody knows. (Not ``strftime``'s month: that is in the PC's
    language, the rest of the window is not.)"""
    try:
        t = datetime.fromisoformat(at)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        t = t.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    today = (now or datetime.now()).date()
    clock = f"{t.hour:02}:{t.minute:02}"
    if t.date() == today:
        return f"today {clock}"
    if t.date() == today - timedelta(days=1):
        return f"yesterday {clock}"
    year = f" {t.year}" if t.year != today.year else ""
    return f"{t.day} {_MONTHS[t.month - 1]}{year} {clock}"


def in_one_line(text: str, chars: int = NOTE_CHARS) -> str:
    """A sentence about a value, without the middle of a very long one: what was chosen stands
    at its beginning, what became of it at its end."""
    text = ", ".join(s for s in text.splitlines() if s.strip())
    if len(text) <= chars:
        return text
    tail = chars // 3
    return f"{text[:chars - tail].rstrip()} … {text[-tail:].lstrip()}"


class Text(QWidget):
    """Text over as many lines as it needs. Not a ``QLabel``: that one breaks lines only
    between words, and a file name or a path of 200 characters is cut off; and it takes a name
    with "<b>" in it for its own markup. Here everything is plain text, pieces may have a
    colour of their own, and after ``lines`` lines (0: never) it ends with "…".

    ``size``: pixels more or less than the font of the app, so a larger font makes all of it
    larger. ``least``: room for that many lines also when there is less to say."""

    def __init__(self, text="", color: str = TEXT, *, size: int = 0, bold: bool = False,
                 lines: int = 0, least: int = 1, center: bool = False,
                 parent: "QWidget | None" = None):
        super().__init__(parent)
        self._color, self._delta, self._bold = color, size, bold
        self.lines, self._least, self._center = lines, least, center
        self._pieces: list = []
        self._laid: dict = {}               # by width: (layout, height, lines, cut)
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.set_text(text)

    def set_text(self, text) -> None:
        """A text, or pieces of it: (text, colour)."""
        pieces = [(text, "")] if isinstance(text, str) else list(text)
        pieces = [(_clean(t), c) for t, c in pieces if t]
        if pieces == self._pieces:
            return
        self._pieces = pieces
        self.setAccessibleName(self.text())
        self._forget()

    def text(self) -> str:
        return "".join(t for t, _c in self._pieces)

    def swap(self, text) -> bool:
        """Another text, when it takes exactly the room of this one. (News must not move what
        stands below.)"""
        old, have = self._pieces, self.heightForWidth(self.width())
        self.set_text(text)
        if self.heightForWidth(self.width()) == have:
            return True
        self.set_text(old)
        return False

    def _forget(self) -> None:
        self._laid.clear()
        self.updateGeometry()
        self.update()

    def text_font(self) -> QFont:
        self.ensurePolished()               # the size comes from the app's style sheet
        font = QFont(self.font())
        font.setPixelSize(max(6, QFontInfo(font).pixelSize() + self._delta))
        font.setBold(self._bold)
        return font

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._forget()

    def _layout(self, pieces: list, width: int) -> tuple:
        text = "".join(t for t, _c in pieces)
        lay = QTextLayout(text, self.text_font())
        option = QTextOption(Qt.AlignmentFlag.AlignHCenter if self._center
                             else Qt.AlignmentFlag.AlignLeft)
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        lay.setTextOption(option)
        formats, at = [], 0
        for t, color in pieces:
            length = len(t.encode("utf-16-le")) // 2        # as Qt counts
            if color:
                look = QTextCharFormat()
                look.setForeground(QColor(color))
                piece = QTextLayout.FormatRange()
                for name, value in (("start", at), ("length", length), ("format", look)):
                    setattr(piece, name, value)     # (plain fields: the stub has them wrong)
                formats.append(piece)
            at += length
        lay.setFormats(formats)
        lay.beginLayout()
        y, starts = 0.0, []
        while (line := lay.createLine()).isValid():
            line.setLineWidth(max(1, width))
            line.setPosition(QPointF(0, y))
            y += line.height()
            starts.append(line.textStart())
        lay.endLayout()
        return lay, int(y + 0.999), starts

    def laid(self, width: int) -> tuple:
        """(layout, height, number of lines, whether there is more than it shows)."""
        have = self._laid.get(width)
        if have is not None:
            return have
        lay, height, starts = self._layout(self._pieces, width)
        # (one line more than allowed is shown: "Show all" would take as much room)
        cut = bool(self.lines) and len(starts) > self.lines + 1
        if cut:
            last = starts[self.lines - 1]           # in UTF-16 units, as Qt counts
            whole = self.text().encode("utf-16-le")
            head = whole[:2 * last].decode("utf-16-le", "ignore")
            rest = whole[2 * last:].decode("utf-16-le", "ignore").split(_LINE)[0]
            end = QFontMetrics(self.text_font()).elidedText(
                rest.rstrip() + " …", Qt.TextElideMode.ElideRight, max(1, width - 2))
            lay, height, starts = self._layout([(head + end, "")], width)
        if len(self._laid) > 8:
            self._laid.clear()
        self._laid[width] = (lay, height, len(starts), cut)
        return self._laid[width]

    def line_height(self) -> int:
        return QFontMetrics(self.text_font()).height()

    def longest_word(self) -> int:
        fm = QFontMetrics(self.text_font())
        return max((fm.horizontalAdvance(w) for w in self.text().split()), default=0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return max(self.laid(width)[1], self._least * self.line_height())

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = QFontMetrics(self.text_font())
        wide = max((fm.horizontalAdvance(s) for s in self.text().split(_LINE)), default=0) + 2
        wide = min(wide, 40 * fm.averageCharWidth())
        return QSize(wide, self.heightForWidth(max(1, wide)))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(4 * self.line_height(), self.line_height())

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setPen(QColor(self._color))
        self.laid(self.width())[0].draw(painter, QPointF(0, 0))
        painter.end()


_LINE = "\u2028"            # what QTextLayout takes for a new line
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clean(text: str) -> str:
    text = str(text).replace("\r\n", "\n").replace("\t", "    ")
    return _CONTROL.sub(" ", text).replace("\n", _LINE)


class Button(QPushButton):
    """A button that is pressed with the mouse or with Space, never with Enter, and once: the
    second click of a double click would hit what has come up in its place."""

    def __init__(self, text: str, tip: str = ""):
        super().__init__(text)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setToolTip(tip)
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()                  # (some desktops press a button with it)
            return
        super().keyPressEvent(event)


class Value(Text):
    """A value of a question: at most ``VALUE_LINES`` lines, then "Show all" below it."""
    opened = Signal()

    def __init__(self, text: str, color: str = TEXT):
        super().__init__("", color, lines=VALUE_LINES)
        self.more = Button("Show all")
        self.more.setParent(self)
        self.more.setCursor(Qt.CursorShape.PointingHandCursor)
        link = "QPushButton{0}{{background:transparent; border:none; padding:1px 0; {1}}}"
        self.more.setStyleSheet(
            link.format("", f"text-align:left; color:{BLUE};")
            + link.format(":hover:enabled", f"color:{BLUE_HOVER};")
            + link.format(":focus", "text-decoration:underline;"))
        self.more.clicked.connect(self._open)
        self.more.hide()
        self.set_text(text)

    def _open(self) -> None:
        self.lines = 0
        self.more.hide()
        self._forget()
        self.opened.emit()

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        high = super().heightForWidth(width)
        return high + (self.more.sizeHint().height() if self.laid(width)[3] else 0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        _lay, high, _n, cut = self.laid(self.width())
        self.more.setGeometry(QRect(0, high, self.more.sizeHint().width(),
                                    self.more.sizeHint().height()))
        self.more.setVisible(cut)


class _Held(QFrame):
    """A frame that stays as high as it was (``hold``), until the window is made wider or
    narrower: then all lines break anew anyway."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self._held_at = -1

    def hold(self) -> None:
        if self.isVisible():
            self._held_at = self.width()
            self.setMinimumHeight(max(self.minimumHeight(), self.height()))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._held_at not in (-1, self.width()):
            self._held_at = -1
            self.setMinimumHeight(0)


class Card(_Held):
    """One question. ``state``:

    - OPEN: its values, each with its button.
    - CLOSED: one line says why (somebody has changed it, the choice was not written), and
      "Look again" shows the values. Still to be decided.
    - DONE: decided here; "Choose again" shows the values once more (AGAIN).
    - ENDED: not open any more, and nobody has decided it in this window.
    """
    OPEN, CLOSED, DONE, AGAIN, ENDED = "open", "closed", "done", "again", "ended"

    picked = Signal(object, int)            # (this card, the number of the choice)
    changed = Signal()                      # other buttons than before, by a click here

    def __init__(self, q: Question):
        super().__init__()
        self.q = q
        self.state = self.OPEN
        self.chosen = -1                    # the choice in use since a click here
        self._next: "Question | None" = None        # came in, shown by "Look again"
        self._past: set = set()             # ids this card has left behind
        self._why = ""                      # the last refusal
        self._note: "tuple[str, str]" = ("", "")        # a closed card's line, its button
        self._small = ""
        self._waiting = ""
        self._v = QVBoxLayout(self)
        self._v.setContentsMargins(12, 10, 12, 10)
        self._v.setSpacing(2)
        self._title = Text(q.title, size=1, bold=True, lines=6)
        self._title.setFocusPolicy(Qt.FocusPolicy.ClickFocus)       # (see ``anchor``)
        self._where = Text(q.where, GREY, size=-1, lines=6)
        self._v.addWidget(self._title)
        self._v.addWidget(self._where)
        self._v.addSpacing(6)
        self._body: "QWidget | None" = None
        self._order: list = []              # the buttons of the face that shows
        self._v.addStretch(1)
        self._rows: dict = {}               # by choice number: (dot, sub, button, value)
        self._wait: "Text | None" = None
        self._show_values()

    # -- what the window asks -------------------------------------------------------------
    @property
    def place(self) -> tuple:
        """What the question is about: the file and the field. The same when the values
        have changed."""
        return place(self.q)

    @property
    def to_decide(self) -> bool:
        return self.state in (self.OPEN, self.CLOSED)

    @property
    def keepable(self) -> bool:
        """The values are on screen and the one in use can be kept."""
        return self.state == self.OPEN and any(c.in_use and c.possible for c in self.q.choices)

    @property
    def anchor(self) -> QWidget:
        """Takes the focus when there is no button for it, and Tab goes on from there. (Qt
        puts only what can have the focus into the order of the Tab key.)"""
        return self._title

    def in_use(self) -> int:
        if self.chosen >= 0:
            return self.chosen
        return next((c.n for c in self.q.choices if c.in_use), -1)

    def buttons(self) -> list:
        """In the order they stand in, for the Tab key."""
        return [] if self._body is None else [
            b for b in self._order if b.isVisibleTo(self._body)]

    # -- faces ----------------------------------------------------------------------------
    def _put(self, body: QWidget) -> None:
        self.hold()
        old, self._body = self._body, body
        if old is not None:
            self._v.removeWidget(old)
            old.hide()
            old.deleteLater()
        self._v.insertWidget(3, body)
        body.show()                         # now: a button that is not up yet takes no focus
        self._v.activate()

    def _show_values(self) -> None:
        q, used = self.q, self.in_use()
        self._title.set_text(q.title)
        self._where.set_text(q.where)
        self._rows, self._order, self._wait = {}, [], None
        known = any(c.possible for c in q.choices)
        body = QWidget()
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        for i, c in enumerate(q.choices):
            on = c.n == used
            dot = Text()
            dot.setFixedWidth(_dot_width(dot))
            value = Value(c.text, TEXT if c.possible else FAINT)
            value.opened.connect(self._opened_value)
            sub = Text("", FAINT, size=-1, lines=3)
            box = QVBoxLayout()
            box.setSpacing(1)
            box.addWidget(value)
            box.addWidget(sub)
            grid.addWidget(dot, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addLayout(box, i, 1)
            b = Button("")
            keep_room = b.sizePolicy()
            keep_room.setRetainSizeWhenHidden(True)
            b.setSizePolicy(keep_room)
            b.setMinimumWidth(BUTTON_WIDTH)
            b.clicked.connect(lambda _=False, n=c.n: self._click(n))
            if known:
                grid.addWidget(b, i, 2, Qt.AlignmentFlag.AlignTop)
            else:
                b.setParent(body)
            b.setVisible(known and c.possible)
            self._rows[c.n] = (dot, sub, b, value)
            self._order += [value.more, b]
            self._dress(c, on, known)
        if not known:
            grid.addWidget(Text(NEWER_NEEDED, GREY), len(q.choices), 1, 1, 2)
        self._put(body)

    def _dress(self, c: Choice, on: bool, known: bool = True) -> None:
        dot, sub, b, _ = self._rows[c.n]
        dot.set_text([("●", BLUE) if on else ("○", FAINT)])
        if sub.text():
            sub.swap(self._sub(c, on, known))
        else:
            sub.set_text(self._sub(c, on, known))
        b.setText(_button_text(c, on))
        b.setAccessibleName(in_one_line(f"{b.text()}: {c.text}"))

    @staticmethod
    def _sub(c: Choice, on: bool, known: bool) -> list:
        parts = [(s, "") for s in (c.who, when(c.at)) if s]
        if on:
            parts.append(("in\u00a0use", BLUE))
        if known and not c.possible:
            parts.append((GONE_VALUE, ""))
        out: list = []
        for p in parts:
            out += [(" · ", ""), p] if out else [p]
        return out

    def _opened_value(self) -> None:
        # not to the button beside it: a second Space would choose
        self.anchor.setFocus(Qt.FocusReason.OtherFocusReason)
        self.changed.emit()

    def _close(self, text: str, button: str, small: str = "") -> None:
        """The card with one line instead of the values."""
        self._note, self._small = (text, button), small
        self._rows, self._order = {}, []
        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(10)
        line = Text(in_one_line(text), lines=4)
        row.addWidget(line, 1)
        if button:
            b = Button(button, CHOOSE_AGAIN_TIP if button == CHOOSE_AGAIN else LOOK_AGAIN_TIP)
            b.setAccessibleName(in_one_line(f"{button}: {self.q.title}"))
            b.clicked.connect(self._reopen)
            row.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
            self._order = [b]
        box.addLayout(row)
        if small:
            box.addWidget(Text(small, GREY, size=-1, lines=3))
        # room for the line that says when this screen shows it: it comes and goes later
        self._wait = Text(self._waiting if self.state == self.DONE else "", GREY, size=-1)
        box.addWidget(self._wait)
        self._put(body)

    def _focus_here(self) -> None:
        """To the button that has come up, or to the card's title: else Qt gives it to the next
        button there is, and Space would decide another question."""
        b = next(iter(self.buttons()), None) if self.state not in (self.OPEN, self.AGAIN) \
            else self._rows.get(self.in_use(), (None, None, None))[2]
        if b is not None and b.isVisibleTo(self):
            b.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.anchor.setFocus(Qt.FocusReason.OtherFocusReason)

    def has_focus(self) -> bool:
        at = QApplication.focusWidget()
        return at is self or (at is not None and self.isAncestorOf(at))

    # -- clicks ---------------------------------------------------------------------------
    def _click(self, n: int) -> None:
        if self.state == self.AGAIN and n == self.chosen:
            self.state = self.DONE          # the same once more: nothing to write
            self._close(*self._note, self._small)
            self._focus_here()
            self.changed.emit()
            return
        self.picked.emit(self, n)

    def _reopen(self) -> None:
        if self.state == self.DONE:
            self.state = self.AGAIN
        else:
            if self._next is not None:
                self._leave(self._next)
            self.state = self.OPEN
        self._show_values()
        self._focus_here()
        self.changed.emit()

    def _leave(self, q: Question) -> None:
        if q.id != self.q.id:
            self._past.add(self.q.id)
            self._past.discard(q.id)
        self.q, self._next, self.chosen = q, None, -1

    def take(self, n: int, d: Decided) -> None:
        """What became of the click on choice ``n``."""
        small = ""
        if d.off:
            small = "Switched off on this PC: " + ", ".join(f"“{p}”" for p in d.off) + "."
        if d.ok:
            self.state, self._why = self.DONE, ""
            self.chosen = d.chosen if d.chosen >= 0 else n
            self._close("✓  " + d.text.lstrip("✓ "), CHOOSE_AGAIN if d.again else "", small)
        elif self.state == self.AGAIN and d.question is None:
            self.state = self.DONE          # the first choice stands; one can try again
            self._close(d.text, CHOOSE_AGAIN, small)
        elif self.state == self.ENDED and d.question is None:
            self._close(d.text, "", small)  # (it ended while the person was asked)
        else:
            self._why = "" if d.question is not None else d.text
            self._next = d.question
            if d.question is not None and d.question.id != self.q.id:
                self._past.add(self.q.id)   # (a look from before the click may still come)
            self.state = self.CLOSED
            self._close(d.text, LOOK_AGAIN, small)
        self._focus_here()

    # -- news -----------------------------------------------------------------------------
    def arrived(self, q: "Question | None", ended: str = "") -> None:
        """A new look at the project: ``q`` is what is open at this place now."""
        focus = self.has_focus()
        if q is None:
            if self.to_decide:
                self.state, self._next = self.ENDED, None
                ended = ended.lstrip("✓ ") or ("" if self._why else ENDED)
                self._close("✓  " + ended if ended else self._why, "")
        elif q.id in self._past or (
                q.id == self.q.id and self.state in (self.DONE, self.AGAIN)):
            return                          # a look from before the last click here
        elif q.id == self.q.id and self.state == self.OPEN:
            self._refresh(q)
            return
        elif self._next is not None and self._next.id == q.id:
            self._next = q
            return
        elif q.id == self.q.id and self.state == self.CLOSED:
            self._next = None               # (what was refused is still as it was)
            return
        else:
            self._why = ""
            self._next = q
            self.state = self.CLOSED
            self._close(CHANGED_HERE if _by_me(self.q, q) else CHANGED, LOOK_AGAIN)
        if focus:
            self._focus_here()

    def _refresh(self, q: Question) -> None:
        """The same question: names, times and what is possible may have changed. The rows stay
        in their order."""
        self.q = q
        self._title.swap(q.title)
        self._where.swap(q.where)
        known = any(c.possible for c in q.choices)
        for c in q.choices:
            if c.n in self._rows:
                b = self._rows[c.n][2]
                focus = b.hasFocus()
                self._dress(c, c.n == self.in_use(), known)
                self._rows[c.n][3].swap(c.text)
                if b.isVisibleTo(self) != (known and c.possible):
                    b.setVisible(known and c.possible)
                    if focus:
                        self._focus_here()
                    self.changed.emit()

    def refresh_times(self) -> None:
        """After midnight "today" is another day."""
        if self._rows:
            self._refresh(self.q)

    def set_waiting(self, text: str) -> None:
        """When this screen shows the choice, if it does not yet."""
        self._waiting = text
        if self._wait is not None:
            self._wait.set_text(text if self.state == self.DONE else "")


def place(q: Question) -> tuple:
    return q.rel, str(q.entry.get("field", "")) or q.id


def _by_me(was: Question, now: Question) -> bool:
    """Whether everything that is new in a question was typed on this PC."""
    have = {(c.text, c.who, c.at) for c in was.choices}
    new = [c for c in now.choices if (c.text, c.who, c.at) not in have]
    return bool(new) and all(c.who.startswith(YOU) for c in new)


def _button_text(c: Choice, on: bool) -> str:
    if c.does == KEEP:
        return "Keep it"
    if c.does == DELETE:
        return "Leave it deleted" if on else "Delete it…"
    return "Keep this" if on else "Use this instead"


def _dot_width(dot: Text) -> int:
    fm = QFontMetrics(dot.text_font())
    return max(fm.horizontalAdvance("●"), fm.horizontalAdvance("○")) + 1


class Line(_Held):
    """Something to know of (``Row``), with what can be done about it. The buttons stand beside
    the text, and below it when the window is too narrow for its words."""
    clicked = Signal(object, str)           # (this line, the button's key)
    MARGIN_X, MARGIN_Y, GAP = 13, 9, 8          # (the first two with the frame's line)

    def __init__(self, row: Row, actions: "tuple[tuple[str, str], ...]" = ()):
        super().__init__()
        self.row = row                      # what stands here, and what a click is about
        self.ended = False
        self._next: "Row | None" = None     # news that need more room, see ``catch_up``
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self._title = Text(row.title, lines=6, parent=self)
        self._title.setFocusPolicy(Qt.FocusPolicy.ClickFocus)       # (see ``Card.anchor``)
        self._sub = Text(row.sub, FAINT, size=-1, lines=6, parent=self)
        self._buttons = []
        for key, text in actions:
            b = Button(text)
            b.setParent(self)
            b.setAccessibleName(in_one_line(f"{text} {row.title}"))
            b.clicked.connect(lambda _=False, k=key: self.clicked.emit(self, k))
            self._buttons.append(b)

    @property
    def anchor(self) -> QWidget:
        return self._title

    def buttons(self) -> list:
        return [] if self.ended else list(self._buttons)

    def say(self, text: str, ended: bool = False) -> None:
        """Another second line: what became of it. ``ended``: the buttons go."""
        focus = any(b.hasFocus() for b in self._buttons)
        self.hold()
        self._sub.set_text(text)
        if ended and not self.ended:
            self.ended = True
            if focus:                       # (not to the next row's buttons)
                self.anchor.setFocus(Qt.FocusReason.OtherFocusReason)
            for b in self._buttons:
                b.hide()
        self._arrange(self.width(), True)
        self.updateGeometry()

    def arrived(self, row: "Row | None") -> None:
        if row is None:
            if not self.ended:
                self.say(ROW_ENDED.get(self.row.kind, ENDED), ended=True)
        elif row == self.row:
            self._next = None
        elif not self.ended:
            was = self.row
            if self._title.swap(row.title) and self._sub.swap(row.sub):
                self.row, self._next = row, None
            else:
                self._title.set_text(was.title)
                self._next = row

    def catch_up(self) -> bool:
        """A click on a row that says something else by now: it shows that, in the room it
        needs, and does nothing else. False: it is as it stands here."""
        row, self._next = self._next, None
        if row is None:
            return False
        self.row = row
        self._title.set_text(row.title)
        self.say(row.sub)
        return True

    # -- its own layout: the height depends on where the buttons stand ----------------------
    def _arrange(self, width: int, place: bool) -> int:
        x, y, inner = self.MARGIN_X, self.MARGIN_Y, max(1, width - 2 * self.MARGIN_X)
        sizes = [b.sizeHint() for b in self.buttons()]
        row = sum(s.width() for s in sizes) + self.GAP * max(0, len(sizes) - 1)
        beside = inner - row - self.GAP if sizes else inner
        below = bool(sizes) and not self._fits(beside)
        column = inner if below else beside
        high = [t.heightForWidth(column) if t.text() else 0 for t in (self._title, self._sub)]
        texts = high[0] + (1 + high[1] if high[1] else 0)
        total = texts
        if below:
            bx, by, line = 0, texts + self.GAP, 0
            for b, s in zip(self.buttons(), sizes, strict=True):
                if bx and bx + s.width() > inner:
                    bx, by = 0, by + line + self.GAP
                if place:
                    b.setGeometry(x + bx, y + by, min(s.width(), inner), s.height())
                bx, line = bx + s.width() + self.GAP, max(line, s.height())
            total = by + line
        elif sizes:
            total = max(texts, max(s.height() for s in sizes))
            bx = x + inner - row
            for b, s in zip(self.buttons(), sizes, strict=True):
                if place:
                    b.setGeometry(bx, y + (total - s.height()) // 2, s.width(), s.height())
                bx += s.width() + self.GAP
        if place:
            top = y if below else y + (total - texts) // 2
            self._title.setGeometry(x, top, column, high[0])
            self._sub.setGeometry(x, top + high[0] + 1, column, high[1])
        return total + 2 * y

    def _fits(self, column: int) -> bool:
        """Beside the buttons there is room for each word, and it does not become a tower."""
        both = (self._title, self._sub)
        return column >= max(t.longest_word() for t in both) + 1 \
            and sum(t.laid(column)[2] for t in both) <= 5

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._arrange(width, False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(420, self._arrange(420, False))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(max((b.sizeHint().width() for b in self._buttons), default=60)
                     + 2 * self.MARGIN_X, 2 * self.MARGIN_Y + self._title.line_height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._arrange(self.width(), True)
