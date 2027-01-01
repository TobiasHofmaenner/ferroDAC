"""A save puts what was changed on this screen into the layout's file, and leaves the rest
of the file alone (DESIGN §8.5.4). No Qt.

The screen does not follow the file while somebody works on it: what colleagues change
reaches the file, and is shown when the layout is opened again. So a screen is often older
than its file, and a save that wrote all of it would take their changes back. It has to know
what was changed *here*. For that the app remembers what the screen held when it last met
the file (``Seen``), and a save compares three things: that, the screen, the file.

* The base is the screen, not the file. What the file has and the screen has not then looks
  like something a colleague added, at this save and at every later one, and stays.
* The base moves when a layout was opened and when a save was written, and at no other time:
  not when a colleague's change arrives, and not when a write failed.
* The result goes into the file and not onto the screen.

Both changed the same value: this screen's counts, the other one is kept beside it as an
open question (``core/sharedstate/conflicts.py``). Whoever has seen a question answers it by
setting the value. So a base also has the questions the screen was opened with, and only
those: one that came later is not answered by somebody who does not know of it.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from typing import Any

from .layoutbase import BASE_KEY, base_note, read_base, safe_canonical, signature
from .projectlock import project_lock
from .projects import layout_lock, put_file
from .recordmerge import VERSION
from .sharedstate import CONFLICTS, Side, classify, merge3, open_conflicts
from .sharedstate.merge3 import followed

log = logging.getLogger("ferrodac")
KIND = classify("layouts/*.json")
SCHEMA: Any = KIND.schema
#: how often a save begins again because somebody else has just written the file
TRIES = 3


def same_file(a: "str | None", b: "str | None") -> bool:
    return bool(a and b) and os.path.normcase(os.path.abspath(str(a))) \
        == os.path.normcase(os.path.abspath(str(b)))


# --- what the screen held when it last met the file ------------------------------------------

@dataclass(frozen=True)
class Seen:
    """The base of the next save of the layout file ``path``, and of no other: the screen as
    it was exported when the layout had just been opened from it, or saved into it.
    ``marks``: the questions of the file (``_conflicts``) that somebody at this screen can
    have seen. Only open ones, wherever they come from: one that was decided stands in the file
    for a moment more, with what was chosen and by whom (``sharedstate/answer.py``). Taken for a
    question here, the next save of this screen would take that as answered once more."""
    path: str
    layout: dict
    marks: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "marks", tuple(m for m in self.marks if not _decided(m)))

    @classmethod
    def of(cls, path: str, layout: dict, marks: Any = ()) -> "Seen":
        """From a live export, which goes on changing. Raises what JSON raises."""
        return cls(path, json.loads(json.dumps(layout)), _entries(marks))

    @cached_property
    def key(self) -> "str | None":
        return safe_canonical(self.layout)

    def without(self, places: Iterable[str]) -> "Seen":
        """The questions about these places were decided on this PC, in the window for that."""
        gone = {*places}
        return replace(self, marks=tuple(m for m in self.marks if m.get("field") not in gone))


def _entries(marks: Any) -> tuple:
    return tuple(m for m in marks if isinstance(m, dict)) if isinstance(marks, (list, tuple)) \
        else ()


def _decided(mark: dict) -> bool:
    """One value is left of it: nothing is asked any more."""
    values = mark.get("values")
    return isinstance(values, list) and len(values) < 2


def marks_of(doc: Any) -> tuple:
    """The questions in a layout file, open or not."""
    return _entries(doc.get(CONFLICTS)) if isinstance(doc, dict) else ()


def asked_in(doc: Any) -> tuple:
    """Of those the ones that a ``Seen`` of the file has."""
    return tuple(m for m in marks_of(doc) if not _decided(m))


# --- the merge -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Saved:
    """``layout`` and ``marks``: what the file holds from now on; ``layout`` None: it was
    deleted, nothing was changed here, and it stays deleted. ``seen``: the base from now on.
    ``asked``: the questions this save has raised, for the user."""
    layout: "dict | None"
    marks: list
    seen: Seen
    asked: list


def merged(path: str, doc: "dict | None", seen: "Seen | None", layout: dict,
           sides: "tuple[Side, Side]", title: str) -> Saved:
    """What was changed on the screen since ``seen``, put into the layout file ``path``, which
    holds ``doc`` (None: it was deleted). ``layout``: the screen now. ``title``: what the user
    calls the layout.

    Without a base (``seen`` None, or of another file) the file gets the whole screen, as up to
    1.4.6: a new layout, one that the user replaces, one whose file could not be read and was
    kept aside, and the first save of a project without colleagues after a 1.4.x has run here.
    In a project with colleagues that cannot be: a layout that is opened without a base is
    shown as the file has it (``ui/app.py``, ``_reopen_bound``)."""
    now = Seen.of(path, layout)
    if seen is None or not same_file(seen.path, path):
        return Saved(now.layout, [*marks_of(doc)], replace(now, marks=marks_of(doc)), [])
    doc, known_marks = without_legacy_keys(doc), seen.marks
    kept = [m for m in known_marks if m.get("field") == ""] if now.key != seen.key else []
    if kept:
        # Somebody had deleted the layout, somebody else went on with it. That has no value to
        # set, so whoever has seen the question and changes anything in the layout answers it.
        known_marks = tuple(m for m in known_marks if m not in kept)
        doc = doc and with_marks(doc, [m for m in marks_of(doc) if m not in kept])
    # Everything beside the layout is the file's. In all three documents alike, so it cannot
    # differ; what a save changes there is not this function's (core/arrangement.py).
    rest = {k: v for k, v in (doc or {"version": 1, "devices": []}).items()
            if k not in ("layout", CONFLICTS)}
    if known_marks:
        rest[CONFLICTS] = [*known_marks]
    screen = {**rest, "layout": now.layout}
    got = merge3(SCHEMA, {**rest, "layout": _ordered_as(doc, seen.layout)}, screen, doc, sides,
                 title=KIND.label.replace("{}", title))
    if any(got.renamed[2].values()):    # (takes two that count their panels: up to 1.4.6)
        log.info("layout %s: a save gave something in the file a new id: %s", title,
                 got.renamed[2])
    open_now = {m.get("field") for m in got.conflicts}
    known = {m.get("field") for m in open_conflicts(SCHEMA, doc)}
    # A question stays known while it is open on this screen and in the file. The file may
    # call the item in question by another id than the screen.
    mine = tuple(m for m in open_conflicts(SCHEMA, screen)
                 if followed(SCHEMA, {**screen, CONFLICTS: [m]}, got.renamed[1])
                 [CONFLICTS][0].get("field") in open_now)
    return Saved(got.value and got.value.get("layout"), got.conflicts,
                 replace(now, marks=mine),
                 [m for m in got.conflicts if m.get("field") not in known])


def _ordered_as(doc: "dict | None", layout: dict) -> dict:
    """``layout`` (a base) with its panels, detectors and processors in the order of the file
    ``doc``, so that the file gets the order of the screen. Nobody sees that order and nobody
    changes it, but each import does, where a layout has groups: their panels go last. The
    file would keep the one it has, and so hold something else than the screen although
    nobody else has changed it: the next start would show it as a colleague's version."""
    filed = doc.get("layout") if doc is not None else None

    def ordered(what: str) -> Any:
        mine, theirs = layout[what], _entries(filed.get(what)) if isinstance(filed, dict) else ()
        if not isinstance(mine, list) or len(_entries(mine)) < len(mine):
            return mine                             # (somebody has edited a file by hand)
        place = {str(e.get("id")): i for i, e in enumerate(theirs)}
        return sorted(mine, key=lambda e: place.get(str(e.get("id")), len(place)))
    return {**layout, **{what: ordered(what) for what in ("panels", "detectors", "processors")
                         if what in layout}}


def without_legacy_keys(doc: "dict | None") -> "dict | None":
    """The file with the cursors of a layout from before 0.39 where they are kept since:
    among the processors. The import reads the old key last and an export does not write it,
    so a cursor that stood under both would get its old name back at every opening. (Its other
    old key, ``markers``, stays: the tags in it are nowhere else for certain, and the import
    does not read it.)"""
    layout = doc.get("layout") if doc is not None else None
    old = layout.get("cursors") if isinstance(layout, dict) else None
    have = layout.get("processors") or [] if isinstance(layout, dict) else None
    if doc is None or not isinstance(layout, dict) or not isinstance(have, list) \
            or not isinstance(old, list) \
            or not all(isinstance(c, dict) and {"id", "source", "mz"} <= c.keys() for c in old):
        return doc
    ids = {p.get("id") for p in have if isinstance(p, dict)}
    new = [{"kind": "cursor", "id": c["id"], "input": c["source"],
            "state": {"mode": "peak", "width": 1.0,
                      **{k: c[k] for k in ("mz", "name", "mode", "width") if k in c}}}
           for c in old if c["id"] not in ids]
    return {**doc, "layout": {**{k: v for k, v in layout.items() if k != "cursors"},
                              "processors": [*have, *new]}}


def sides(me: Side, doc: "dict | None", written: "float | None", now: float,
          version: int) -> "tuple[Side, Side]":
    """The screen and the file as the two sides of a merge. ``written``: when the file was
    changed last (None: unknown), ``version``: of the project's record.

    What was just typed has to be the value that counts. Stamps count whole seconds and
    clocks differ, so the screen's is later than all that the file knows of. Of the file
    nobody knows who wrote it: neither a record nor a folder says it."""
    times = [_time(v.get("at")) for m in marks_of(doc) for v in _entries(m.get("values"))]
    return (replace(me, at=max(now, 1 + max((written or 0.0, *times))), version=VERSION),
            Side(at=min(written or now, now) - 1, ref=f"v{version}"))


def _time(at: Any) -> float:
    try:
        return datetime.fromisoformat(at).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


def with_marks(data: dict, marks: list) -> dict:
    """A layout file's ``data`` with these questions, where a merge has them as well."""
    out = {k: v for k, v in data.items() if k != CONFLICTS}
    return SCHEMA.arranged({**out, CONFLICTS: marks}) if marks else out


# --- into the file ------------------------------------------------------------------------------

class StillChanging(OSError):
    """Somebody else wrote the file again and again while it was merged. Nothing is written."""


def replace_file(path: str, make: Callable[[], tuple], folder: str = "") -> Any:
    """``make()`` reads the file at ``path`` and returns ``(its new bytes, or None to leave it;
    anything)``; the latter is returned. The new bytes only replace what they were made from:
    a worker puts colleagues' changes into the folder at any time, and the lock that would keep
    it out is not waited for longer than ``brief()`` does. ``folder``: of the project, for a
    file that is not one folder below it, as a layout is."""
    with (project_lock(folder) if folder else layout_lock(path)).brief():
        for _ in range(TRIES):
            before = file_bytes(path)
            raw, got = make()
            if file_bytes(path) != before:
                continue
            if raw is not None:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                put_file(path, raw)
            return got
    raise StillChanging(f"{os.path.basename(path)} is being changed by somebody else")


def file_bytes(path: str) -> "bytes | None":
    """What the file holds, or None when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


# --- the base on the disk -------------------------------------------------------------------------

def note(stem: str, seen: Seen, session: "str | None", held: "str | None",
         wrote: bool, merges: bool, missing: bool = False) -> "dict | None":
    """What this machine's working session notes of the layout file ``stem`` (``BASE_KEY``), so
    that the next start has a base. ``session``: the canonical layout the session holds,
    ``held``: what the file held when it was last read or written here; ``wrote`` and
    ``merges`` as in ``base_note``, ``missing``: it is known already that not all of it is in
    the file any more (``may_be_missing``). The base is only written out when it is not the
    session's own layout: when a save has failed."""
    out = base_note(stem, held, seen.key, wrote=wrote, merges=merges)
    if out is not None:
        if seen.key != session:
            out["screen"] = seen.layout
        if seen.marks:
            out["marks"] = [*seen.marks]
        if missing:
            out["missing"] = True
    return out


def seen_of(session: dict, stem: str, path: str, doc: Any) -> "Seen | None":
    """The base of the working session ``session``, bound to the layout file ``path`` (``stem``)
    that holds ``doc`` (None: not readable). None when nobody can tell what was changed in the
    session: a version up to 1.4.6 has written its note and an edit was not saved after that, or
    has written none at all and the two differ. Then the caller does as they did."""
    mine: Any = session.get("layout")
    filed: Any = doc.get("layout") if isinstance(doc, dict) else None
    key, there = safe_canonical(mine), safe_canonical(filed)
    if key is not None and key == there:            # the session shows the file, so its
        return Seen.of(path, mine, marks_of(doc))   # questions as well, whoever put them
    base = read_base(session, stem)
    if base is None:
        return None
    held, here, _wrote = base
    kept = session[BASE_KEY]
    marks = kept.get("marks")
    if here is not None:
        if here == signature(key):                  # nothing unsaved; and the file as it was
            return Seen.of(path, mine, marks_of(doc) if signature(there) == held else marks)
        if here == signature(safe_canonical(kept.get("screen"))):
            return Seen.of(path, kept["screen"], marks)
    return Seen.of(path, filed, marks) if there is not None and signature(there) == held else None


def may_be_missing(session: dict, stem: str, doc: "dict | None") -> bool:
    """Whether something that was written into the layout file here may not be in ``doc``, what
    it holds now, because a colleague's version has replaced it or put it back. Then the
    session is kept beside the project before the file is shown in its place."""
    base = read_base(session, stem)
    if base is None or base[2] or session[BASE_KEY].get("missing"):
        return True
    kept = session[BASE_KEY]
    return "file" in kept and not kept.get("merges") and \
        kept["file"] != signature(safe_canonical((doc or {}).get("layout")))
