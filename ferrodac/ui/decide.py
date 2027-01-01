"""The window "Changes to decide", and the two signs in the status bar that lead there.

The window shows the rows of ``core/decisions.py`` and passes every click to an ``Actions``. It
reads and writes no file itself and never decides anything by itself.
"""

from __future__ import annotations

from typing import Protocol

from ..core.decisions import Decided, Question, Row


class Actions(Protocol):
    """What the window asks the application to do (``MainWindow``; a stand-in in tests). All of
    it is called on the GUI thread and returns at once. After anything that changed a file the
    application looks at the folder again and hands the window new ``Lists``."""

    def choose(self, q: Question, n: int) -> Decided: ...
    def choose_again(self, q: Question, n: int) -> Decided:
        """Another choice for a question that was answered in this window. ``q``: as it was
        before the answer."""
        ...
    def keep_all(self, questions: "list[Question]") -> "dict[str, Decided]":
        """Everything stays as it is now: one write per file. By the id of the question."""
        ...
    def open_copy(self, row: Row) -> None: ...
    def open_used(self, row: Row) -> None: ...
    def delete_copy(self, row: Row) -> "str":
        """For everybody. "" or why it was not done."""
        ...
    def keep_back(self) -> None: ...
    def delete_back(self) -> None: ...
    def your_name(self) -> None: ...
    def opened(self) -> None:
        """The window was opened or got the focus: what was typed is saved first."""
        ...
    def closed(self) -> None: ...
