"""What people have to decide in a project, and what they should know of: the rows of the
window "Changes to decide" (``ui/decide.py``) and of the API.

When two people change the same value, both values are kept in the file and the newer one
counts (DESIGN 8.6.7). Here the questions of all typed files of a folder are made into rows a
person can read, next to the kept copies of documents, the files that were put back, and the
ones another program holds open.

Plain data, no Qt. A row is never changed: a new look at the folder gives new rows. ``id`` is
made from the project's folder, the file and the entry as it is, so a click on a row that is
out of date is refused and cannot decide something else.
"""

from __future__ import annotations

from dataclasses import dataclass, field

USE, KEEP, DELETE = "use", "keep", "delete"         # what a button of a question does
GONE, COPY, BACK, WAITING = "gone", "copy", "back", "waiting"       # the kinds of a ``Row``


@dataclass(frozen=True)
class Choice:
    """One value of a question."""
    n: int                  # its number in the entry, the oldest value first (``answer``'s ``n``)
    text: str               # as a person reads it: “Main chamber”, "range: 0 to 10"
    who: str = ""           # "You, on this PC", "Ben · CRYO-PC", "another PC"
    at: str = ""            # when it was typed, ISO in UTC; "" when nobody knows
    in_use: bool = False    # the value the file holds now
    possible: bool = True   # False: it names something that is not there any more
    does: str = USE         # USE, KEEP, DELETE


@dataclass(frozen=True)
class Question:
    """The same thing was changed in two places. ``choices``: the one in use first, then the
    newest first."""
    id: str
    rel: str                # the file, "/" between folders
    entry: dict             # the question as the file has it
    title: str              # "Chart “Chamber pressure” › title", with the name it has NOW
    where: str              # "Layout “Bakeout”"
    choices: tuple = ()
    mine: bool = False      # one of the values was typed on this PC
    item: str = ""          # for KEEP/DELETE: what it is about, 'the gauge “Load lock”'


@dataclass(frozen=True)
class Row:
    """Something to know of, not a question."""
    id: str
    kind: str               # GONE, COPY, BACK, WAITING
    title: str
    sub: str = ""
    rel: str = ""           # the file the row is about
    of: str = ""            # COPY: the file the project uses; "" when it is gone
    new: bool = False       # COPY: it came after the window was last open here


@dataclass(frozen=True)
class Lists:
    """Everything the window shows of one project."""
    pid: str = ""
    name: str = ""          # the project's
    mine: tuple = ()        # Questions: this PC typed one of the values
    others: tuple = ()      # Questions between other PCs
    gone: tuple = ()        # Rows: values typed here that are not there any more
    copies: tuple = ()
    back: tuple = ()        # files that were missing and are there again
    waiting: tuple = ()     # files another program holds open
    pcs: tuple = ()         # (name, version, whether it is too old to ask), all PCs known

    @property
    def count(self) -> int:
        """What the chip and the heading of the window say."""
        return len(self.mine)

    @property
    def look(self) -> bool:
        """Nothing to decide, but something a person should see once."""
        return bool(self.back) or any(r.new for r in self.copies)

    @property
    def old(self) -> tuple:
        return tuple(p for p in self.pcs if p[2])

    def question(self, id: str) -> "Question | None":
        return next((q for q in (*self.mine, *self.others) if q.id == id), None)


@dataclass(frozen=True)
class Decided:
    """What became of a click."""
    ok: bool
    text: str                       # the sentence for the card, or why nothing was done
    question: "Question | None" = None      # as it is in the file now, when it is still open
    chosen: int = -1                # the number of the choice that is in use now
    again: bool = True              # whether "Choose again" is offered
    off: tuple = field(default=())  # procedures that are switched off on this PC because of it
