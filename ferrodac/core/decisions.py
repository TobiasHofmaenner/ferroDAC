"""What people have to decide in a project, and what they should know of: the rows of the
window "Changes to decide" (``ui/decide.py``) and of the API, and what a click does.

When two people change the same value, both values are kept in the file and the newer one
counts (DESIGN 8.6.8). Here the questions of all typed files of a folder are made into rows a
person can read, next to the kept copies of documents, the files that were put back, and the
ones another program holds open.

    here = Here(folder, me, ...)                    what only the running app knows, a snapshot
    look(here, cache) -> Lists                      all rows; on a worker, one look at a time
    ended(here, questions) -> {id: sentence}        what became of questions; on a worker
    choose(project, here, question, n, ...)         a click, on the window's thread, which
    choose_again(..., was)   keep_all(...)          takes as long as a save
    delete_copy(project, here, row)                 a row's button, likewise
    looked(folder, lists)                           somebody has the window open

Plain data, no Qt. A row is never changed: a new look at the folder gives new rows. ``id`` is
made from the project, its folder, the file and the entry as it is, and the entry travels with
the row. So a click on a row that is out of date is refused and cannot decide something else.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import Any

from . import gitnotes
from . import recordmerge as merging
from .decisionwords import DELETE, KEEP, USE, Words, day, one_line, when
from .gitmerge import _short, copy_of
from .gitobjects import Git, GitFailed, old
from .projectlock import project_lock
from .projects import deleting, put_file
from .recordmerge import PROJECT, SOURCES, VERSION, is_layout
from .recordstate import RecordStore
from .sharedstate import Side, answer, classify, conflicts, dump, open_conflicts, to_switch_off
from .sharedstate.text import loose, read
from .sharedstate.types import MISSING, Keyed, Map, Record, equal, pick, rows

log = logging.getLogger("ferrodac")

GONE, COPY, BACK, WAITING = "gone", "copy", "back", "waiting"       # the kinds of a ``Row``
YOU, SOMEBODY = "You, on this PC", "another PC"     # ``Choice.who``, beside names
PROCEDURES = "procedures/instances.json"
NAMES = "source_names.json"
#: the files that can have a question, beside the layouts, in the order the window has them.
#: (For a channel's colour the newer one counts; only a later version could ask there.)
_FILES = (PROJECT, NAMES, SOURCES, PROCEDURES, "source_colors.json")

KEEP_GONE = 14 * 86400.0    # s that a row about something gone again stays
AT_ONCE = 5                 # so many rows of one file and moment, the rest is counted
ONE_MOMENT = 10.0           # s
SEEN = "looked.json"        # in .git/ferrodac: the copies somebody here has seen in the window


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


# --- what the lists are made of --------------------------------------------------------------

@dataclass(frozen=True)
class Here:
    """Whose window it is, and what only the running app knows. Made on the window's thread,
    with copies of its mappings: a worker reads it."""
    folder: str
    me: Side                            # the name and the PC's label, no time
    pid: str = ""
    name: str = ""                      # the project's
    open_layout: str = ""               # "layouts/Main.json": its questions come first
    channels: Mapping[str, str] = field(default_factory=dict)       # {source key: its name}
    #: {id of a procedure: {setting: what the procedure's dialog calls it}}
    settings: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    back: tuple = ()                    # files that were missing and are there again
    agents: Mapping[str, str] = field(default_factory=dict)         # {PC: version}, by the hub


class Cache:
    """What the last look has read, so that the next one reads only what was changed since.
    For one look at a time, on any thread."""

    #: a file that was written less than that before it was read is read again the next time:
    #: written twice within a tick of the disk's clock, it looks the same
    TICK = 2.0

    def __init__(self) -> None:
        self.start("")

    def start(self, folder: str) -> None:
        self.folder = folder
        self._files: dict = {}          # {path: (stamp, bytes)}
        self._asked: dict = {}          # {file: (bytes, document, open questions)}
        self._history: tuple = ("", {}) # (the branch's head, {PC: version})
        self._waits: dict = {}          # {file: (the version that waits, since, from whom)}
        self.key: Any = None
        self.lists = Lists()

    def read(self, path: str) -> "bytes | None":
        try:
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            have = self._files.get(path, (None, None))
            if have[0] == stamp:
                return have[1]
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            self._files.pop(path, None)
            return None
        except OSError:                 # a folder, or another program has it: as it was
            return self._files.get(path, (None, None))[1]
        raw = have[1] if have[1] == raw else raw        # (the same object is soon compared)
        self._files[path] = (stamp if time.time() - st.st_mtime > self.TICK else None, raw)
        return raw

    def questions(self, rel: str, raw: bytes) -> tuple:
        """(The document, its open questions); nothing is parsed twice, and a file without
        questions, which is most of them, not at all."""
        have = self._asked.get(rel)
        if have is None or have[0] is not raw:
            have = self._asked[rel] = (raw, *_questions(rel, raw))
        return have[1:]

    def versions(self, head: str) -> dict:
        """{PC: the version of its newest commit}: who has worked here in the last 90 days.
        1.4.0 and older do not say which PC it was."""
        if head != self._history[0]:
            found: dict = {}
            try:
                with Git(self.folder) as git:
                    for c in sorted(git.commits("--since=90.days", "HEAD"), key=lambda c: c.at):
                        if c.version:
                            found[c.bench] = c.version
            except (GitFailed, OSError, subprocess.SubprocessError) as exc:
                log.info("versions of the PCs in %s: %s", self.folder, exc)
            self._history = head, found
        return self._history[1]

    def waits(self, rel: str, has: Any, now: float) -> tuple:
        """(Since when, from which PC) a newer version of a file waits. Nobody notes the time;
        it is when it was first seen waiting."""
        have = self._waits.get(rel)
        if have is None or have[0] != has:
            whose = ""
            try:
                with Git(self.folder) as git:
                    sha = git.line("log", "-1", "--no-merges", "--format=%H", "HEAD", "--",
                                   f":(literal){rel}")
                    whose = git.commits("-1", sha)[0].bench if sha else ""
            except (GitFailed, OSError, subprocess.SubprocessError) as exc:
                log.info("whose version of %s waits: %s", rel, exc)
            have = self._waits[rel] = (has, now, whose)
        return have[1:]


def document(here: Here, cache: Cache, rel: str) -> "dict | None":
    """What a file of the project held at the last look; None: nothing that can be read."""
    raw = cache.read(_path(here, rel)) if rel else None
    return None if raw is None else cache.questions(rel, raw)[0] or read(raw)[0]


def _questions(rel: str, raw: "bytes | None") -> tuple:
    doc = read(raw)[0] if raw is not None and b"_conflicts" in raw else None
    return doc, [e for e in open_conflicts(_schema(rel), doc) if isinstance(e.get("field"), str)] \
        if doc is not None else []


def _schema(rel: str) -> Any:
    return classify(rel).schema


# --- the look ----------------------------------------------------------------------------------

def look(here: Here, cache: "Cache | None" = None, now: "float | None" = None) -> Lists:
    """All rows of the project. With the ``cache`` of the last look it costs next to nothing
    when nothing has changed, and the same ``Lists`` come back. It reads only whole files, so
    it needs no lock. Raises nothing that a damaged file could cause."""
    cache, now = cache or Cache(), time.time() if now is None else now
    if cache.folder != here.folder:
        cache.start(here.folder)
    files = {rel: raw for rel in _typed(here) if (raw := cache.read(_path(here, rel))) is not None}
    notes = {kind: cache.read(f"{here.folder}.{kind}") for kind in ("asked", "gone", "mine")}
    copies, head = _copies(here.folder), _head(here.folder)
    behind, seen = (cache.read(gitnotes.path(here.folder, name)) for name in ("behind.json", SEEN))
    key = here, files, notes, copies, head, behind, seen, time.localtime(now)[:3]
    if key == cache.key:
        return cache.lists
    asked = [(rel, cache.questions(rel, raw)) for rel, raw in files.items()]
    words = _words(here, files.get(NAMES))
    typed = _typed_here(here)
    found = [_question(here, words(rel, doc), e, typed)
             for rel, (doc, entries) in asked for e in entries]
    cache.lists = Lists(
        here.pid, here.name, tuple(q for q in found if q.mine),
        tuple(q for q in found if not q.mine),
        tuple(_gone(here, files, words, {(rel, e["field"]) for rel, (_, es) in asked for e in es},
                    now)) if notes["gone"] else (),
        tuple(_copy_rows(here, copies, seen, now)), _back(here),
        tuple(_waiting(here, cache, now)) if behind else (), _pcs(here, cache.versions(head)))
    cache.key = key
    return cache.lists


def _path(here: Here, rel: str) -> str:
    return os.path.join(here.folder, *rel.split("/"))


def _typed(here: Here) -> list:
    """The files that can have a question, as the window has them: the open layout first."""
    try:
        names = os.listdir(_path(here, "layouts"))
    except OSError:
        names = []
    layouts = sorted((f"layouts/{n}" for n in names if is_layout(f"layouts/{n}")),
                     key=lambda r: (r != here.open_layout, r.casefold(), r))
    return [*layouts, *_FILES]


def _words(here: Here, names: "bytes | None") -> Callable:
    """How to get the ``Words`` of a file. A channel that the app does not know at the moment
    still goes by the name it has in this project."""
    own = (read(names)[0] or {}).get("names") if names else None
    channels = {**({k: v for k, v in own.items() if isinstance(v, str) and v}
                   if isinstance(own, dict) else {}), **here.channels}
    return lambda rel, doc: Words(rel, doc, channels, here.settings)


def _typed_here(here: Here) -> dict:
    """{(file, field): the values without a name that were typed on this PC}"""
    out: dict = {}
    for rel, where, key in RecordStore(here.folder).note("asked") or ():
        out.setdefault((rel, where), set()).add(key)
    return out


def _question(here: Here, words: Words, entry: dict, typed: Mapping) -> Question:
    mark = answer.mark_of(entry)
    try:
        used = answer.in_use(mark).key
    except answer.NotHere:
        used = ""
    at, texts = words.at(mark.path), words.texts(mark)
    values = [c.value for c in mark.claims.values()]
    ours = {k for k, c in mark.claims.items() if _is_ours(here, c)} \
        | typed.get((words.rel, mark.path), set())
    choices = [Choice(n, texts[c.key], _who(c, c.key in ours), c.at, c.key == used,
                      can and bool(used), words.does(at, c.value, values))
               for n, (c, can) in enumerate(answer.possible(words.schema, words.doc, entry))]
    return Question(
        _id(here, words.rel, answer.token(mark)), words.rel, entry, words.title(mark),
        words.where(mark), tuple(sorted(choices, key=lambda c: (not c.in_use, -c.n))),
        not ours.isdisjoint(mark.claims),
        words.item(mark) if any(c.does != USE for c in choices) else "")


def _is_ours(here: Here, c: Any) -> bool:
    return bool(c.bench) and c.bench == here.me.bench


def _who(c: Any, ours: bool) -> str:
    return YOU if ours else " · ".join(dict.fromkeys(filter(None, (c.by, c.bench)))) or SOMEBODY


def _id(here: Here, *what: str) -> str:
    return hashlib.sha256("\0".join((here.pid, os.path.normcase(here.folder), *what)).encode(
        "utf-8", "surrogateescape")).hexdigest()[:12]


# --- what somebody typed here and is gone again ------------------------------------------------

def _gone(here: Here, files: dict, words: Callable, open_now: set, now: float) -> Iterator[Row]:
    """The rows of the note ``gone`` that still fit, the newest first. Of one file and moment
    a few, and how many more there are: whoever gets a whole old layout back is not helped by a
    hundred lines."""
    store = RecordStore(here.folder)
    again = {(rel, path) for rel, path, *_ in store.note("mine") or ()}
    moments: list = []
    for rel, entry, at in sorted((r for r in store.note("gone") or ()
                                  if isinstance(r[2], (int, float)) and now - r[2] < KEEP_GONE),
                                 key=lambda r: -r[2]):
        same = next((m for m in moments if m[0] == rel and m[1] - at < ONE_MOMENT), None)
        if same is None:
            moments.append((rel, at, [entry]))
        else:
            same[2].append(entry)
    shown: set = set()
    for rel, at, entries in moments:
        said = words(rel, read(files[rel])[0] if rel in files else None)
        found = []
        for what, title, sub in _undone(here, said, files, [
                e for e in entries if isinstance(e.get("field"), str)
                or (rel, tuple(e.get("field") or ())) not in again], open_now):
            if (rel, what) not in shown:        # (the newest moment of a place counts)
                shown.add((rel, what))
                about = said.file if what else ""
                found.append(Row(_id(here, GONE, rel, what, str(at)), GONE, title, " · ".join(
                    filter(None, (about, sub, when(at, datetime.fromtimestamp(now))))), rel))
        yield from found[:AT_ONCE]
        if len(found) > AT_ONCE:
            yield Row(_id(here, GONE, rel, "more", str(at)), GONE, f"and {len(found) - AT_ONCE} more",
                      f"{said.file} · {when(at, datetime.fromtimestamp(now))}", rel)


def _undone(here: Here, words: Words, files: dict, entries: list, open_now: set) -> Iterator:
    """(The place, what is gone, what is there instead) for the entries of one moment, as
    ``ProjectRecords`` notes them: a question nobody has answered, or the path of a value that
    was published from here, as ``recordmerge.changes`` has it."""
    rel, parts = words.rel, {}
    for e in entries:
        where = e.get("field")
        if isinstance(where, str):
            if row := _unanswered(here, words, e):
                if not _asked_above(rel, where, open_now):
                    yield row
            continue
        path: Any = tuple(where or ())
        ours = e.get("here")
        if path and rel not in files:
            continue
        there = merging.value(files, rel, path)
        if not path or merging.is_item(path):
            if (ours is None) == (there is None):
                continue                            # it is so again
            place = place_of(path)
            if _asked_above(rel, place, open_now):
                continue
            name = words.file if not path else _thing(words, path, str(ours or there))
            if there is None:
                yield place, f"{name} is not there any more", ""
            else:
                yield place, f"{name} is there again", "you had deleted it"
        elif (placed := _placed(words, path)) is not None:
            for place, below, said in _by_input(words, path, *placed, ours, there):
                parts.setdefault(place, []).append((below, said))
    for where, changed in parts.items():
        at = words.at(where)
        if at is None or _asked_above(rel, where, open_now):
            continue
        is_now = at.values[0]
        ours = _with(is_now, sorted(changed, key=lambda c: c[1] is not None))
        if not equal(ours, is_now):
            was, now = map(one_line, words.pair(at, ours, is_now))
            yield where, words.called(at), f"yours was {was}, now it is {now}"


def place_of(path: tuple) -> str:
    """The path of an item, as ``recordmerge.facts`` has it, as the path of a question."""
    if not path:
        return ""
    nth, _, key = path[-1].partition(" ")
    return "".join(conflicts.field_step(p) for p in path[:-1])[1:] \
        + conflicts.entry_step(key, int(nth))


def _asked_above(rel: str, where: str, open_now: set) -> bool:
    """Whether the place, or what it is in, is asked about: then it stands there."""
    return any((rel, above) in open_now for above in conflicts.above(where))


def _unanswered(here: Here, words: Words, entry: dict) -> "tuple | None":
    """A question that an older ferroDAC has dropped from the file."""
    try:
        mark = answer.mark_of(entry)
        used = answer.in_use(mark)
    except answer.NotHere:
        return None
    at = words.at(mark.path)
    if at is None:
        return None
    kept, is_now = used.value is conflicts.KEPT, at.values[0]
    if is_now is MISSING if kept else not equal(is_now, used.value):
        return None                     # somebody has decided it since
    other = max((c for c in mark.claims.values() if c.key != used.key),
                key=lambda c: (_is_ours(here, c), c.rank), default=None)
    if other is None:
        return None
    ours = _is_ours(here, other)
    if kept:
        return mark.path, words.title(mark), \
            ("you had" if ours else "another PC had") + " deleted it, it stays"
    was, now = map(one_line, words.pair(at, other.value, is_now))
    return mark.path, words.title(mark), \
        f"{'yours' if ours else 'the other value'} was {was}, now it is {now}"


def _thing(words: Words, path: tuple, said: str) -> str:
    """An item that is, or was, called ``said`` (``recordmerge.value``: its title as JSON, or
    its id)."""
    *above, last = path
    part, key = str(above[-1]) if above else "", str(last).partition(" ")[2]
    name = _json(said, said)
    item = {"id": key, "key": key, "kind": {"cur": "cursor"}.get(key.rstrip("0123456789"))
            or key.rpartition("-")[0] or key.rstrip("0123456789"),
            "title": name, "name": name, "state": {"name": name}}
    return words.called_item(part, key, item)


def _placed(words: Words, path: tuple) -> "tuple | None":
    """A path of ``recordmerge.facts`` as the path of a question, and what is left of it inside
    a value that is one (the minimum of a range, a setting); None: its item is not there."""
    node: Any = words.schema
    value: Any = words.doc
    out = ""
    for i, step in enumerate(path):
        node = pick(node, value)
        if isinstance(node, Record):
            keys = next((k for k in node.together.values() if step in k), None)
            out += conflicts.field_step("+".join(keys) if keys else step)
            if keys:
                return out[1:], path[i:]
            value = value.get(step, MISSING) if isinstance(value, dict) else MISSING
            node = node.node_of(step)
        elif isinstance(node, Map):
            out += conflicts.entry_step(step)
            value = value.get(step, MISSING) if isinstance(value, dict) else MISSING
            node = node.item
        elif isinstance(node, Keyed):
            nth, _, key = step.partition(" ")
            value = rows(node, value).get((key, int(nth)), MISSING) if isinstance(value, list) \
                else MISSING
            if value is MISSING:
                return None
            out += conflicts.entry_step(key, int(nth))
            node = node.item
        else:
            return out[1:], path[i:]
    return out.removeprefix("/"), ()


def _by_input(words: Words, path: tuple, where: str, below: tuple, ours: "str | None",
              there: "str | None") -> Iterator:
    """A gauge shows one channel. So which one is a line of the gauge, as it is a question of the
    gauge (``Map.single``), and not one of the channel with all that it goes into."""
    at = words.at(where)
    alone = at.node.single if at is not None and isinstance(at.node, Map) else None
    if alone is None:
        yield where, below, ours
        return
    had, has = ([m for m in (_json(t, None) for t in _list(_json(text, None))) if isinstance(m, str)]
                for text in (ours, there))
    rest = [m for m in had if not alone(m)]
    if {*rest} != {m for m in has if not alone(m)}:
        yield where, below, loose([loose(m) for m in rest]) if rest else None
    for m in sorted(filter(alone, {*had} ^ {*has})):
        item = words.at(conflicts.place(("layout", "panels"), m))
        if item is not None and item.values[0] is not MISSING:
            yield where.removesuffix(conflicts.entry_step(path[-1])) + conflicts.entry_step((m,)), \
                (), loose(path[-1]) if m in had else None


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _with(value: Any, changed: "Iterable[tuple[tuple, str | None]]") -> Any:
    """``value`` as it was with these [(where in it, its JSON text, None for nothing)]."""
    out = copy.deepcopy(value)
    for where, text in changed:
        said = MISSING if text is None else _json(text, text)
        if isinstance(said, list):      # the members of a set, each as a text of its own
            said = [_json(m, m) for m in said]
        if not where:
            out = said
            continue
        at = out = out if isinstance(out, dict) else {}
        *within, last = where
        for step in within:
            at[step] = at[step] if isinstance(at.get(step), dict) else {}
            at = at[step]
        at.pop(last, None) if said is MISSING else at.update({last: said})
    return out


def _json(text: Any, other: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return other


# --- the other rows ------------------------------------------------------------------------------

def _copies(folder: str) -> tuple:
    return tuple(sorted(
        os.path.relpath(os.path.join(at, name), folder).replace(os.sep, "/")
        for at, _, names in os.walk(os.path.join(folder, "conflicts")) for name in names))


def _copy_rows(here: Here, copies: tuple, seen: "bytes | None", now: float) -> Iterator[Row]:
    had = _json(seen, {})
    had = had.get("copies") if isinstance(had, dict) else None
    found = [(rel, *read_back) for rel in copies if (read_back := copy_of(rel))]
    names = [os.path.basename(of) for _, of, *_ in found]
    for rel, of, whose, date in sorted(found, key=lambda f: f[3], reverse=True):
        name = os.path.basename(of)
        try:
            at = day(datetime.fromisoformat(date), datetime.fromtimestamp(now))
        except ValueError:
            at = date
        what = "This PC's version" if whose == _short(here.me.bench, 24) else \
            "The version that came from the other PCs" if whose == "merged" else \
            "The version from another PC" if whose == "unknown" else f"The version from {whose}"
        yield Row(_id(here, COPY, rel), COPY, of if names.count(name) > 1 else name,
                  f"{what}, {at}", rel, of if os.path.lexists(_path(here, of)) else "",
                  not (isinstance(had, list) and rel in had))


def _back(here: Here) -> tuple:
    n = len(here.back)
    return (Row(_id(here, BACK, *here.back), BACK, f"{n} file{'s' if n != 1 else ''}",
                ", ".join(here.back)),) if n else ()


def _waiting(here: Here, cache: Cache, now: float) -> Iterator[Row]:
    for rel, note in sorted(gitnotes.behind(here.folder).items()):
        if note["kind"] == "held":
            since, whose = cache.waits(rel, note["has"], now)
            yield Row(_id(here, WAITING, rel, loose(note["has"])), WAITING, os.path.basename(rel),
                      f"A newer version{f' from {whose}' if whose else ''} waits since "
                      + when(since, datetime.fromtimestamp(now)).removeprefix("today "), rel)


def _head(folder: str) -> str:
    """What changes when the branch does, without asking git."""
    def text(*name: str) -> str:
        with open(os.path.join(folder, ".git", *name), encoding="utf-8") as fh:
            return fh.read().strip()
    try:
        head = text("HEAD")
        ref = head.removeprefix("ref: ")
        try:
            return text(*ref.split("/")) if ref != head else head
        except FileNotFoundError:           # packed, or nothing is committed yet
            return next((line for line in text("packed-refs").splitlines()
                         if line.endswith(f" {ref}")), "")
    except (OSError, ValueError):
        return ""


def _pcs(here: Here, versions: Mapping) -> tuple:
    """Every PC that works with this project, this one first. What the hub says of one that is
    connected now is newer than its last commit."""
    every = {**versions, **{k: v for k, v in here.agents.items() if v},
             **({here.me.bench: VERSION} if here.me.bench else {})}
    return tuple((name, version.partition("+")[0], old(version)) for name, version in sorted(
        every.items(), key=lambda p: (p[0] != here.me.bench, p[0].casefold())))


def looked(folder: str, lists: Lists) -> None:
    """Somebody has the window open and sees these rows: the copies in them are not news any
    more, on this PC. (Any thread; it writes one small file, if anything is new.)"""
    if any(r.new for r in lists.copies) and os.path.isdir(os.path.join(folder, ".git")):
        path = gitnotes.path(folder, SEEN)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            put_file(path, json.dumps({"copies": [r.rel for r in lists.copies]}).encode())
        except OSError as exc:              # (they are news a little longer)
            log.info("could not note which copies were seen: %s", exc)


def ended(here: Here, questions: Iterable[Question]) -> dict:
    """{id: sentence} of questions that are not open any more, where that is known: "✓  Ben ·
    CRYO-PC has chosen “Main chamber”." as long as the file says who it was, which is for a moment
    only (``sharedstate/answer.py``); and that the layout or the item is not there any more,
    which nobody may have decided: it can have another name."""
    out: dict = {}
    for q in questions:
        if is_layout(q.rel) and not os.path.lexists(_path(here, q.rel)):
            out[q.id] = NO_LAYOUT
            continue
        doc = read(_bytes(_path(here, q.rel)) or b"")[0]
        mark = conflicts.read(doc).get(q.entry["field"])
        if mark is None or len(mark.claims) != 1:
            if doc is not None and _item_is_gone(q, doc):
                out[q.id] = f"{_first_up(q.item) or 'This'} is not there any more."
            continue
        (c,) = mark.claims.values()
        alternatives = [o.key for o, _ in answer.possible(_schema(q.rel), doc or {}, q.entry)]
        chosen = next((x for x in q.choices if x.n < len(alternatives)
                       and alternatives[x.n] == c.key), None)
        if chosen is not None:
            who = "You have" if _is_ours(here, c) else f"{_first_up(_who(c, False))} has"
            out[q.id] = f"✓  {who} chosen {_quoted(chosen.text)}." if chosen.does == USE else \
                f"✓  {who} {'kept' if chosen.does == KEEP else 'deleted'} {q.item}."
    return out


def _item_is_gone(q: Question, doc: dict) -> bool:
    """Whether the chart, the procedure that the question is about, or is in, is missing."""
    try:
        at: Any = answer.place(_schema(q.rel), doc, q.entry["field"])
    except answer.NotHere:
        return False
    while at.up is not None:
        if isinstance(at.node, Keyed) and at.values[0] is MISSING:
            return True
        at = at.up
    return False


def _bytes(path: str) -> "bytes | None":
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _first_up(text: str) -> str:
    return text[:1].upper() + text[1:]


def _quoted(text: str) -> str:
    """A value in a sentence: a word of ours ("on", "no channel") gets the marks that a
    person's text has already."""
    text = one_line(text, 120)
    return f"“{text}”" if text[:1].isalpha() and "·" not in text and ":" not in text else text


# --- a click ---------------------------------------------------------------------------------------

AGAIN_OWN = "You have changed this since. Please choose again."
AGAIN = "Somebody has just changed this. Please look again."
SINCE = "This was changed after your choice. It stays as it is now."
NO_LAYOUT = "This layout is not there any more."
NOT_SAVED = "Not done: your last change could not be saved. Try again."
NEWER = "This needs a newer ferroDAC."
ELSEWHERE = "This belongs to another project. Open that one first."


def belongs(here: Here, q: Question) -> bool:
    """Whether the question is one of this project and folder. Only the open project can be
    decided in: what is typed is saved first, and the screen has to follow, and both are of
    the open one."""
    try:
        return q.id == _id(here, q.rel, answer.token(answer.mark_of(q.entry)))
    except answer.NotHere:
        return False


def choose(project: Any, here: Here, q: Question, n: int, *,
           save: "Callable[[], bool] | None" = None,
           switch_off: "Callable[[list], list] | None" = None,
           delete_layout: "Callable[[str], Any] | None" = None,
           online: bool = True, now: "float | None" = None) -> Decided:
    """Choice ``n`` of a question counts from now on. On the window's thread: it takes as long
    as a save, and waits for nobody.

    ``save``: puts what was typed on this screen into the open layout's file, and says whether
    that worked. It is called first, if the question is one of that layout: what was typed
    last counts as well. ``switch_off(ids)``: of these procedures the ones that were switched
    on on this PC, and are not any more when it returns (``ProcedureRunner.switched_on(path,
    ids, True)``). It is called before the file is written: a procedure that comes back, or
    gets another script, must not run because of this click. ``delete_layout(name)``: the app's
    way to delete a layout, else the project's."""
    c = next((c for c in q.choices if c.n == n), None)
    if c is None or not c.possible:
        return Decided(False, NEWER if not any(x.possible for x in q.choices) else AGAIN, q)
    return _decide(project, here, q, c, answer.answer, save, switch_off,
                   delete_layout or project.delete_layout, online, now)


def choose_again(project: Any, here: Here, q: Question, n: int, was: int, *,
                 save: "Callable[[], bool] | None" = None,
                 switch_off: "Callable[[list], list] | None" = None,
                 online: bool = True, now: "float | None" = None) -> Decided:
    """Another choice, ``q`` being the question as it was before the first, and ``was`` the
    number of what was chosen then. Only as long as that is still there: what somebody has made
    of it since, this person has not seen. As ``choose``; when nothing could be written the
    first choice stands, and one can try ``again``."""
    c = next((c for c in q.choices if c.n == n), None)
    if c is None:
        return Decided(False, SINCE, again=False)
    d = _decide(project, here, q, c, partial(answer.answer_again, was=was), save, switch_off,
                None, online, now)
    if d.question is q:
        return replace(d, question=None)
    if d.ok or d.question is not None:      # (it is asked about anew)
        return d
    return replace(d, text=NO_LAYOUT if d.text == NO_LAYOUT else SINCE, again=False)


def keep_all(project: Any, here: Here, questions: Iterable[Question], *,
             save: "Callable[[], bool] | None" = None, online: bool = True,
             now: "float | None" = None) -> "dict[str, Decided]":
    """What is in use stays, for all of these: each file is written once. By the id of the
    question. One that is not open any more, or that needs a newer ferroDAC, is left alone,
    and the others are decided."""
    out: dict = {}
    by_file: dict = {}
    for q in questions:
        by_file.setdefault(q.rel, []).append(q)
    who = _decider(here, now)
    for rel, qs in by_file.items():
        was_open = _open_ids(here, rel) if save and rel == here.open_layout else set()
        if save and rel == here.open_layout and not save():
            out.update({q.id: Decided(False, NOT_SAVED, q) for q in qs})
            continue
        done: list = []
        why = ""
        try:
            project.change_file(rel, _keeping(_schema(rel), qs, who, done))
        except (OSError, ValueError) as exc:
            why, done = "" if isinstance(exc, FileNotFoundError) else _not_written(rel, exc), []
        for q in qs:
            used = next((c for c in q.choices if c.in_use), None)
            if q.id in done and used is not None:
                out[q.id] = Decided(True, _done(q, used, online), None, used.n, _again(q, used))
            elif why:
                out[q.id] = Decided(False, why, q)
            else:
                out[q.id] = _refused(here, q, q.id in was_open)
    return out


def delete_copy(project: Any, here: Here, row: Row) -> str:
    """A kept copy goes, for everybody: "" or why not. Who deletes a file in ferroDAC says so
    first (``projects.deleting``); without that it would count as missing and come back."""
    if row.kind != COPY or row.id != _id(here, COPY, row.rel) or not copy_of(row.rel):
        return ELSEWHERE
    path = _path(here, row.rel)
    with project_lock(here.folder).brief():
        deleting(project.path, path)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass                            # somebody else was faster
        except OSError as exc:
            gitnotes.unmark(project.path, [row.rel])
            log.warning("%s cannot be deleted: %s", row.rel, exc)
            return _not_written(row.rel, exc)
    return ""


def is_back(here: Here, row: Row) -> bool:
    """Whether the row names exactly the files that are back now: the buttons are for all of
    them, also for one that the person has not read."""
    return row.kind == BACK and any(row.id == r.id for r in _back(here))


def _keeping(schema: Any, questions: list, who: Any, done: list) -> Callable:
    """For ``Project.change_file``: these questions are answered with what is in use; ``done``
    gets the ids of those that were open."""
    def change(doc: dict) -> "dict | None":
        done[:] = [q.id for q in questions]
        with suppress(answer.NotHere):      # (nearly always, and then much the quickest)
            return answer.keep(schema, doc, [q.entry for q in questions], who)
        done.clear()
        for q in questions:
            with suppress(answer.NotHere):
                doc = answer.keep(schema, doc, [q.entry], who)
                done.append(q.id)
        return doc if done else None
    return change


def _decider(here: Here, now: "float | None") -> conflicts.Claim:
    return replace(replace(here.me, at=time.time() if now is None else now).claim(None), commit="")


def _decide(project: Any, here: Here, q: Question, c: Choice, how: Callable,
            save: Any, switch_off: Any, delete_layout: Any, online: bool,
            now: "float | None") -> Decided:
    was_open = False
    if save is not None and q.rel == here.open_layout:
        was_open = q.id in _open_ids(here, q.rel)
        if not save():
            return Decided(False, NOT_SAVED, q)
    who, schema, off = _decider(here, now), _schema(q.rel), {}

    def change(doc: dict) -> dict:
        new = how(schema, doc, q.entry, c.n, who)
        if q.rel == PROCEDURES and switch_off is not None:
            ids = to_switch_off(*(dump(classify(q.rel), d) for d in (doc, new)))
            names = {str(i.get("id")): i.get("name") for i in new.get("instances") or ()
                     if isinstance(i, dict)}
            off.update({i: str(names.get(i) or i) for i in (switch_off(ids) if ids else ())})
        return new
    try:
        if not q.entry["field"] and c.does == DELETE:
            _delete(project, here, q, delete_layout, who)
        else:
            project.change_file(q.rel, change)
    except answer.NotHere:
        d = _refused(here, q, was_open)
    except FileNotFoundError:
        d = Decided(False, NO_LAYOUT if is_layout(q.rel) else AGAIN)
    except (OSError, ValueError) as exc:
        log.warning("a choice in %s was not written: %s", q.rel, exc)
        d = Decided(False, _not_written(q.rel, exc), q)
    else:
        d = Decided(True, _done(q, c, online), None, c.n, _again(q, c))
    return replace(d, off=tuple(off.values()))


def _delete(project: Any, here: Here, q: Question, delete_layout: Any, who: Any) -> None:
    """The layout itself. Only if exactly this question is open: somebody may have worked in
    it since."""
    path = _path(here, q.rel)
    with project_lock(here.folder).brief():
        with open(path, "rb") as fh:
            doc = read(fh.read())[0]
        if doc is None or delete_layout is None:
            raise answer.NotHere(q.rel)
        answer.keep(_schema(q.rel), doc, [q.entry], who)
        delete_layout(q.rel[len("layouts/"):-len(".json")])
    if os.path.lexists(path):
        raise PermissionError(path)


def _open_ids(here: Here, rel: str) -> set:
    return {_id(here, rel, answer.token(answer.mark_of(e)))
            for e in _questions(rel, _bytes(_path(here, rel)))[1]}


def _refused(here: Here, q: Question, was_open: bool) -> Decided:
    """The question is not as the person saw it. ``was_open``: it was until a moment ago, when
    what was typed here was saved."""
    raw = _bytes(_path(here, q.rel))
    if raw is None:
        return Decided(False, NO_LAYOUT if is_layout(q.rel) else AGAIN)
    doc, entries = _questions(q.rel, raw)
    found = next((e for e in entries if e["field"] == q.entry["field"]), None)
    if found is None:
        return Decided(False, AGAIN_OWN if was_open else AGAIN)
    words = _words(here, _bytes(_path(here, NAMES)))(q.rel, doc)
    is_now = _question(here, words, found, _typed_here(here))
    if words.at(q.entry["field"]) is None:
        return Decided(False, NEWER, is_now)
    return Decided(False, AGAIN_OWN if was_open else what_changed(q, is_now), is_now)


def what_changed(was: Question, now: Question) -> str:
    """What to say of a question that is not as the person saw it: whether all that is new in
    it was typed on this PC."""
    had = {(c.text, c.at) for c in was.choices}
    new = [c for c in now.choices if (c.text, c.at) not in had]
    return AGAIN_OWN if new and all(c.who == YOU for c in new) else AGAIN


def _not_written(rel: str, exc: Exception) -> str:
    name = f"“{rel[len('layouts/'):-len('.json')] if is_layout(rel) else os.path.basename(rel)}”"
    if isinstance(exc, ValueError):
        return f"Not done: {name} cannot be read."
    if isinstance(exc, PermissionError) or exc.__class__.__name__ == "StillChanging":
        return f"Not done: another program has {name} open."
    return f"Not done: {name} could not be written ({getattr(exc, 'strerror', None) or exc})."


def _again(q: Question, c: Choice) -> bool:
    """Whether another choice can follow: not when the item is out of the file with all that
    belonged to it, and not for a whole layout (that one is deleted as always)."""
    return bool(q.entry["field"]) and (c.does != DELETE or q.rel == PROCEDURES)


def _done(q: Question, c: Choice, online: bool) -> str:
    if c.does == USE:
        what = f"{_quoted(c.text)} is in use."
    else:
        became = ("stays", "is there again, switched off") if c.does == KEEP \
            else ("stays deleted", "is deleted")
        what = f"{_first_up(q.item)} {became[not c.in_use]}."
    return f"{what} It goes to every PC{'' if online else ' when the hub is there again'}."
