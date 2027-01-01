"""What a test does with "Changes to decide" in a real window: wait until the app has looked, open
the window, click a value or a button, read a card, put a question into a file. ``b`` is a PC of
tests/harness/two_windows.py."""

from __future__ import annotations

import json
import time

from ferrodac.core import projects
from ferrodac.core.sharedstate import Side, classify, dump, merge_file
from ferrodac.ui.decide import SETTLE_S
from ferrodac.ui.decidecards import Text
from tests.harness.two_windows import PID, pump


def looked(b):
    """What the chip and the window know when nothing is under way any more."""
    d = b.w._deciding
    d.look()
    assert pump(b.qapp, cond=lambda: not (d._look_timer.isActive() or d._looking)
                and d.lists is not None)
    return d.lists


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
