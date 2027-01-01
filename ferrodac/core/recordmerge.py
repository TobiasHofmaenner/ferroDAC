"""A hub record merged into the files of a project folder, and the record made from them.

A record is what the hub keeps of a project: its name, description, channels, bookmarks,
campaign, the address of its repository and every layout as text, all under one version
number. Up to 1.4.6 an arriving record replaced the files of the folder. Here it is one
side of a merge: the base is the last record this bench had, the other side the files as
they are. The merge of a single file is ``core/sharedstate``; this module knows how a
record and a folder fit together.

    documents(rec)                         a record as the files it speaks of
    record_of(files, last, version)        the files as a record
    news(files, rec, own)                  what the files say and the record does not
    take_in(files, base, rec, me, sent)    the merge of an arriving record
    next_base(base, now, got)              the base of the merge after that one
    unanswered(before, after, theirs)      questions that an older version has dropped
    typed_here(rel, raw, entry, typed)     which of its nameless values are this bench's
    is_about(rel, raw, entry, path, pair)  whether a question is about that place, or what it is in
    only_connects(path, pair, items)       whether just the connections of these items changed
    changes(before, after)                 what somebody did, one entry per value or thing
    taken_back(mine, docs, files)          what of our published changes a record has undone

``files`` is always ``{relpath: bytes}`` of all typed files of the folder ("/" between
folders, on every system). A file that is there but cannot be read as JSON says nothing:
it is neither an edit nor a deletion.

Pure: no Qt, no git, no disk, no clock. The same input gives the same bytes on every bench,
which is why two benches that merge the same things do not publish at each other for ever.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .projectgit import strip_credentials
from .projects import _safe, canonical_layout, span_time
from .sharedstate import Side, answer, classify, conflicts, dump, follow_ids, merge_file, open_conflicts
from .sharedstate.conflicts import KEPT
from .sharedstate.merge3 import followed
from .sharedstate.schema_layout import _made_by
from .sharedstate.text import loose, read
from .sharedstate.types import MISSING, Keyed, Map, Record, edited, essence

#: what this code writes, for a merge to know which fields it can have left out on purpose.
#: Not ``ferrodac.__version__``: a checkout calls itself 1.4.6-12-gabc12 or 0.0.0+dev.
VERSION = "1.5.0"

PROJECT, SOURCES = "project.json", "sources.json"
#: typed files a record does not carry. They come by git, and only follow the new ids that
#: the merge of a layout gives (``follow_ids``).
FOLLOWERS = ("source_names.json", "source_colors.json", "procedures/instances.json")

Files = dict[str, bytes]


def is_layout(rel: str) -> bool:
    return rel.startswith("layouts/") and rel.endswith(".json") and rel.count("/") == 1


def _doc(raw: "bytes | None") -> "dict | None":
    return None if raw is None else read(raw)[0]


# --- a record as files, and files as a record --------------------------------------------

def documents(rec: dict) -> Files:
    """The files a record speaks of; {} for the empty record of a project that no hub has
    confirmed yet. The wire leaves out what is empty. For the fields every version sends,
    that is written out here as empty; the others say nothing and stay out (DESIGN 8.6.7)."""
    if not rec.get("id"):
        return {}
    project = {k: rec[k] for k in ("id", "name", "created", "version", "git_remote")
               if rec.get(k)}
    project["description"] = rec.get("description", "")
    project["favorites"] = {"windows": _bookmarks(rec.get("windows"))}
    if rec.get("span_t0"):
        project["span"] = {"t0": rec["span_t0"], "t1": rec.get("span_t1") or None}
    out = {PROJECT: dump(classify(PROJECT), project),
           # (their order in a record is random)
           SOURCES: dump(classify(SOURCES), {"sources": [
               {"key": k} for k in sorted(set(map(str, rec.get("sources") or ())))]})}
    for name, text in (rec.get("layouts") or {}).items():
        out[f"layouts/{_safe(name)}.json"] = text.replace("\r\n", "\n").encode("utf-8")
    return out


def record_of(files: Files, last: dict, version: int, modified: str = "") -> dict:
    """The record the files make, as ``Project.to_record`` makes it. A file that says nothing
    leaves what ``last``, the hub's record, has of it."""
    meta = _doc(files.get(PROJECT)) or _doc(documents(last).get(PROJECT)) or {}
    # (no such file is an empty list; one that holds something else says nothing)
    rows = (_doc(files[SOURCES]) or {}).get("sources") if SOURCES in files else []
    keys = [r.get("key") if isinstance(r, dict) else r for r in rows] \
        if isinstance(rows, list) else last.get("sources") or ()
    layouts, known = {}, {_safe(n): t for n, t in (last.get("layouts") or {}).items()}
    for rel in sorted(filter(is_layout, files)):
        name = rel[len("layouts/"):-len(".json")]
        if _readable(files[rel]):
            layouts[name] = files[rel].decode("utf-8-sig").replace("\r\n", "\n")
        elif name in known:
            layouts[name] = known[name]
    favorites, span = (v if isinstance(v, dict) else {}
                       for v in (meta.get("favorites"), meta.get("span")))
    t0 = span_time(span.get("t0")) or 0.0
    return {"id": _text(meta.get("id")), "name": _text(meta.get("name")),
            "description": _text(meta.get("description")),
            "created": _text(meta.get("created")),
            "modified": modified, "origin_id": "", "version": version, "deleted": False,
            "git_remote": strip_credentials(_text(meta.get("git_remote")))
            or last.get("git_remote", ""),
            "sources": sorted({str(k) for k in keys if k}),
            "windows": _bookmarks(favorites.get("windows")), "layouts": layouts,
            "span_t0": t0, "span_t1": (span_time(span.get("t1")) or 0.0) if t0 else 0.0}


@functools.lru_cache(maxsize=32)
def _readable(raw: bytes) -> bool:
    return _doc(raw) is not None


def _bookmarks(windows: Any) -> list:
    return [{"name": _text(w.get("name")), "t0": _number(w.get("t0")),
             "t1": _number(w.get("t1"))} for w in _list(windows) if isinstance(w, dict)]


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _text(v: Any) -> str:
    return "" if v is None else str(v)


def _number(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def news(files: Files, rec: dict, own: bool = False) -> list:
    """The files that say something the record does not: [] when there is no reason to
    publish. Compared by what a person put there (``edited``): not the order of keys, line
    ends, 1 for 1.0, time stamps, or what the app fills in by itself.

    ``own``: an edit of this bench has not reached the hub yet. Then a layout also counts
    where 1.4.x would see a difference (``canonical_layout``: a slider moved, a toggle
    switched, the panels in another order), and so do a shared arrangement and the address
    of the repository. No exchange can come of it: the flag goes with the publish, and only
    a person sets it again."""
    mine, theirs = documents(record_of(files, rec, 0)), documents(rec)
    return [rel for rel in sorted(mine.keys() | theirs.keys())
            if mine.get(rel) != theirs.get(rel)
            and _says_more(rel, _doc(mine.get(rel)), _doc(theirs.get(rel)), own)]


def _says_more(rel: str, x: "dict | None", y: "dict | None", own: bool) -> bool:
    if x is None or y is None:              # only one has it, or the record's is damaged
        return True
    if edited(_schema(rel), x, y):
        return True
    if not own:
        return False
    if rel == PROJECT:
        return bool(x.get("git_remote")) and x["git_remote"] != y.get("git_remote")
    return is_layout(rel) and bool(
        canonical_layout(x.get("layout")) != canonical_layout(y.get("layout"))
        or x.get("arrangement") and loose(x["arrangement"]) != loose(y.get("arrangement")))


def _schema(rel: str) -> Any:
    return classify(rel).schema


# --- single values -----------------------------------------------------------------------
# Remembered, because a take-in asks for the same file several times. Only a few: a big
# layout is some 200 KB, and what is made of it here is more.

@functools.lru_cache(maxsize=32)
def facts(rel: str, raw: bytes) -> dict:
    """What a person put into a file, ``{path: text}``, one entry per value. An item of a
    list has its number among equal ids before its id:
    ``("layout", "panels", "0 chart-3", "title")``. Without open questions."""
    doc = _doc(raw)
    return {} if doc is None else dict(_flat((), essence(
        _schema(rel), {k: v for k, v in doc.items() if k != "_conflicts"})))


def _flat(path: tuple, said: Any) -> Iterator:
    """What ``essence`` gives, as (path, text) of every single value."""
    if isinstance(said, dict) and said:
        for k, v in said.items():
            yield from _flat((*path, k), v)
    elif said is not MISSING:
        yield path, loose(said)


def questions(rel: str, raw: bytes) -> dict:
    """The entries under ``_conflicts``: ``{("_conflicts", field): text}``."""
    return {("_conflicts", m["field"]): loose(m) for m in entries(raw)}


def entries(raw: "bytes | None") -> list:
    """The questions in a file, answered ones and those of a later version included."""
    if raw is None or b"_conflicts" not in raw:
        return []
    return [m for m in _list((_doc(raw) or {}).get("_conflicts"))
            if isinstance(m, dict) and isinstance(m.get("field"), str)]


def differences(files: Files, other: Files) -> set:
    """Every value that differs, as (file, path, what ``files`` says; None: nothing). Finer
    than ``news``, and with the open questions."""
    out = set()
    for rel in files.keys() | other.keys():
        if files.get(rel) != other.get(rel):
            x, y = ({("",): "there", **facts(rel, v), **questions(rel, v)}
                    if v is not None else {} for v in (files.get(rel), other.get(rel)))
            out |= {(rel, k, x.get(k)) for k in x.keys() | y.keys() if x.get(k) != y.get(k)}
    return out


# --- the merge ---------------------------------------------------------------------------

@dataclass
class Merge:
    """``asked``: (file, entry) of the questions open in the result. ``aside``: (file, bytes,
    why) of a version that could not be read and is not in the result. ``renamed``: what the
    ids of our files are called from now on, {file: {space: {old: new}}}."""
    files: Files
    asked: list = field(default_factory=list)
    aside: list = field(default_factory=list)
    renamed: dict = field(default_factory=dict)


Sides = tuple[Side, Side]


def merge_trees(base: Files, ours: Files, theirs: Files,
                sides: "Sides | Callable[[str], Sides]") -> Merge:
    """Three versions of the typed files -> one. The layouts first. What names an item that
    got a new id there follows it, in all three versions, before it is merged itself.
    ``sides``: who changed the files, or a function that says it per file."""
    of = sides if callable(sides) else lambda _rel: sides
    out = Merge({})
    trees = [dict(v) for v in (base, ours, theirs)]
    names: tuple = ({}, {}, {})

    def merge(rel: str) -> None:
        b, o, t = (v.get(rel) for v in trees)
        if o is not None and b == o == t and b"_conflicts" not in o:
            out.files[rel] = o              # most layouts: not worth reading
            return
        got = merge_file(rel, b, o, t, of(rel))
        out.aside.extend((rel, a.data, a.why) for a in got.aside)
        data = got.data
        if got.merged:
            out.asked.extend((rel, c) for c in got.conflicts)
        else:                               # neither can be read: theirs, which is what
            data = o if t is None else t    # everybody else has
            if None not in (o, t):
                out.aside.append((rel, o, "neither version can be read"))
        if data is not None:
            out.files[rel] = data
        for mine, new in zip(names, got.renamed, strict=True):
            if any(new.values()):
                mine[rel] = new

    every = sorted({rel for v in trees for rel in v})
    for rel in filter(is_layout, every):
        merge(rel)
    out.renamed = names[1]
    if any(names):
        trees = [{**v, **follow_ids(v, n)} if n else v for v, n in zip(trees, names, strict=True)]
    for rel in every:
        if not is_layout(rel):
            merge(rel)
    return out


def hub_side(rec: dict) -> Side:
    """A record names no author, and any version may have written it."""
    return Side(_when(rec), str(rec.get("version", "")), version=None, record=True)


def _when(rec: dict) -> "float | None":
    try:
        return datetime.fromisoformat(rec.get("modified") or "").timestamp()
    except ValueError:
        return None


def take_in(files: Files, base: Files, rec: dict, me: Side,
            sent: "dict | None" = None) -> Merge:
    """``rec`` arrives. ``base``: what the last record taken in said (``next_base``); ``me``:
    who works here, and when something was last changed here.

    ``sent``: our last publish, if the hub may have taken it although its answer never came
    (a crash, a broken link). Then it may be in ``rec``, with a colleague's changes on top.
    So what we did is put onto ``rec`` in two steps, base -> sent and sent -> files. In one
    step a chart of ours that comes back would look like a second new one."""
    before = files
    files = {r: v for r, v in _channels_once(files).items() if r not in FOLLOWERS}
    theirs, first = documents(rec), None
    if sent is not None:
        ours = documents(sent)
        first = merge_trees(_kept_by_others(base, ours, theirs), ours, theirs, (
            Side(_when(sent), str(sent["version"]), me.by, me.bench, VERSION, record=True),
            hub_side(rec)))
        base, theirs = ours, first.files
        for rel, names in first.renamed.items():    # the rest of our edits is about those
            base, files = ({**v, rel: _with_new_ids(rel, v[rel], names)} if rel in v else v
                           for v in (base, files))
    got = merge_trees(_kept_by_others(base, files, theirs), files, theirs, (me, hub_side(rec)))
    if first is not None:
        got.renamed = _one_after_the_other(first.renamed, got.renamed)
        got.aside[:0] = first.aside
    # What no record carries names our items, so it goes by our new ids alone.
    got.files.update({r: v for r, v in {**before, **follow_ids(before, got.renamed)}.items()
                      if r in FOLLOWERS})
    return got


def _kept_by_others(base: Files, files: Files, theirs: Files) -> Files:
    """``next_base`` leaves a question about an item out while we have something unsent in it: if
    the answer is to delete it, ours is news. But when it arrives and says that the item stays,
    there is nothing to ask any more, whatever we have typed into it. Then it is an answer to
    the question that we have, which goes back into the base."""
    out = dict(base)
    for rel in filter(is_layout, files.keys() & theirs.keys() & base.keys()):
        said = {m["field"]: m["values"][0] for m in entries(theirs[rel])
                if _keeps_an_item(m) and len(m["values"]) == 1}
        doc = _doc(base[rel]) if said else None
        if doc is None:
            continue
        there = {m["field"] for m in entries(base[rel])}
        back = []                           # (who has deleted it since has answered, too)
        for m in entries(files[rel]):
            kept, item = said.get(m["field"]), _item(doc, m["field"])
            if kept and item is not None and m["field"] not in there and _keeps_an_item(m) \
                    and not any(isinstance(v, dict) and v.get("deleted")
                                and _second(v) >= _second(kept) for v in m["values"]):
                back.append({**m, "in_force": item})
        if back:
            doc["_conflicts"] = [*entries(base[rel]), *back]
            out[rel] = dump(classify(rel), doc)
    return out


def _with_new_ids(rel: str, raw: bytes, names: dict) -> bytes:
    doc = _doc(raw)
    return raw if doc is None else dump(classify(rel), followed(_schema(rel), doc, names))


def _one_after_the_other(first: dict, then: dict) -> dict:
    """Two renamings {file: {space: {old: new}}} as one."""
    out = {}
    for rel in first.keys() | then.keys():
        a, b = first.get(rel, {}), then.get(rel, {})
        out[rel] = {space: {**b.get(space, {}), **{
            old: b.get(space, {}).get(new, new) for old, new in a.get(space, {}).items()}}
            for space in a.keys() | b.keys()}
    return out


def _channels_once(files: Files) -> Files:
    """A channel that stands twice in sources.json (git's line merge makes that of two equal
    additions) only once: a record names it once, and to delete it would take only one."""
    doc = _doc(files.get(SOURCES))
    rows = _list(doc.get("sources")) if doc else []
    seen: dict = {}
    for r in rows:
        seen.setdefault(str(r.get("key") if isinstance(r, dict) else r), r)
    if len(seen) == len(rows):
        return files
    return {**files, SOURCES: dump(classify(SOURCES), {**(doc or {}), "sources": list(seen.values())})}


# --- the base of the next merge ------------------------------------------------------------

_ITEM = re.compile(r"layout/(panels|detectors|processors)\[([^\]]+)\]")


def next_base(base: Files, now: Files, got: Files) -> Files:
    """The base of the merge after this one: ``now``, what the record says, with two
    corrections. Both are about an item that was deleted there and changed here, which stays
    and asks (``got``, the merge's result).

    What we kept stays in the base, as both sides last had it. Else two benches that kept the
    same chart seem to have made a new one each, and then there are two.

    And the question about it is not in the base while we have something unsent in that item:
    whoever changes it *after* the question was put has answered it, and our change is from
    before. Any other question is there, also while we have changed something else: it can be
    answered by the time we are heard, and without it in the base we would ask it again. So
    can one that we have answered ourselves (``got`` does not ask it any more), when somebody
    else was faster once more."""
    out = dict(now)
    for rel in filter(is_layout, got):
        if rel not in now:
            if rel in base:
                out[rel] = base[rel]
            continue
        if b"_conflicts" not in now[rel] + got[rel]:
            continue
        doc = _doc(now[rel])
        if doc is None:
            continue
        if any(map(_keeps_an_item, entries(now[rel]))):
            asked = {m["field"] for m in entries(got[rel]) if len(_list(m.get("values"))) > 1}
            ours = [path for _rel, path in changes({rel: now[rel]}, {rel: got[rel]})]
            doc["_conflicts"] = [m for m in entries(now[rel]) if not (
                _keeps_an_item(m) and m["field"] in asked
                and any(is_about(rel, got[rel], m, path) for path in ours))]
            out[rel] = dump(classify(rel), doc)
        kept = [m["field"] for m in entries(got[rel]) if _keeps_an_item(m)]
        had = _doc(base.get(rel)) if kept else None
        if had is None:
            continue
        for found in filter(None, map(_ITEM.fullmatch, kept)):
            part, key = found.groups()
            mine, there = ([i for i in _list(_part(d, part)) if isinstance(i, dict)
                            and i.get("id") == key] for d in (had, doc))
            if mine and not there and isinstance(_part(doc, part), list):
                _part(doc, part).extend(mine)
        out[rel] = dump(classify(rel), doc)
    return out


def _item(doc: dict, field: str) -> "dict | None":
    """The item of a layout that a question is about."""
    found = _ITEM.fullmatch(field)
    return next((i for i in _list(_part(doc, found[1])) if isinstance(i, dict)
                 and i.get("id") == found[2]), None) if found else None


def _second(value: dict) -> str:
    return str(value.get("at"))[:len("2027-01-01T12:00:00")]


def _part(doc: dict, name: str) -> Any:
    layout = doc.get("layout")
    return layout.get(name) if isinstance(layout, dict) else None


def _keeps_an_item(entry: dict) -> bool:
    """Whether a question is "deleted on one side, changed on the other"."""
    return any(isinstance(v, dict) and v.get("kept") for v in _list(entry.get("values")))


# --- what went away without anybody here having done it ---------------------------------------

def unanswered(before: Files, after: Files, theirs: Files) -> list:
    """(file, entry) of the questions that were open in ``before`` and are gone in ``after``
    without a choice: a 1.4.0-1.4.2 has written the layout without them, which counts as an
    answer (DESIGN 8.6.7). Nobody has edited the field, it holds the same. ``theirs``: the
    files that arrived. A person who has chosen the value in force leaves the same picture,
    so a question is only named when those show that one of these versions wrote them."""
    out = []
    for rel, raw in before.items():
        if raw == after.get(rel) or not entries(raw):
            continue
        was, now = _doc(raw), _doc(after.get(rel))
        if was is None or now is None or not _dropped(rel, was, _doc(theirs.get(rel))):
            continue
        still = [m["field"] for m in entries(after[rel])]
        rest = {k: v for k, v in now.items() if k != "_conflicts"}
        touched = facts(rel, raw) != facts(rel, after[rel])
        for m in open_in(rel, was):
            f = m["field"]
            if _keeps_an_item(m) and touched:
                continue                    # an edit of that item is the answer
            asked_above = any(f == s or f.startswith(s + "/") or s == "" for s in still)
            # open again if put into what is there now: the field holds the same as before
            if not asked_above and open_conflicts(_schema(rel), {**rest, "_conflicts": [m]}):
                out.append((rel, m))
    return out


def _dropped(rel: str, was: dict, arrived: "dict | None") -> bool:
    """Whether a 1.4.0-1.4.2 wrote the version of a layout that arrived. It drops all that
    these do not know: not only the questions, but the arrangement and the order of the
    channels as well. Nobody else clears those; only the order of a panel goes with the panel,
    or with the last but one of its channels."""
    if not is_layout(rel) or arrived is None or "_conflicts" in arrived:
        return False
    there = {str(p.get("id")) for p in _list(_part(arrived, "panels")) if isinstance(p, dict)}
    order = was.get("panel_order")
    return bool(was.get("arrangement")) and "arrangement" not in arrived or \
        "panel_order" not in arrived and isinstance(order, dict) and not there.isdisjoint(order)


def open_in(rel: str, doc: Any) -> list:
    """The questions in a document that somebody can answer with one of their values. Not what
    a rule has found in several files (sharedstate/tree.py), which ends when one of the files
    is changed: no version writes such an entry yet, but a later one may, beside this one."""
    return [e for e in open_conflicts(_schema(rel), doc)
            if isinstance(e.get("field"), str) and not conflicts.is_rule(e)]


def open_questions(files: Files) -> list:
    """(file, entry) of every question that is open in ``files``."""
    return [(rel, e) for rel, raw in files.items() if entries(raw)
            for e in open_in(rel, _doc(raw))]


def typed_here(rel: str, raw: bytes, entry: dict, typed: list) -> list:
    """Which alternatives of a question came from this bench, of those that carry no name:
    their ``Claim.key``. A hub record does not say who made it. So when a colleague merges
    ours with an edit of his, ours stands in the question without an author, and only here it
    can be told: ``typed``, rows that begin with (file, path, value) as ``changes`` has them,
    is what was edited here."""
    doc, schema = _doc(raw), _schema(rel)
    nameless = [c for m in conflicts.read({"_conflicts": [entry]}).values()
                for c in m.claims.values() if not (c.by or c.bench)]
    rows = [(path, new) for r, path, new, *_ in typed if r == rel] if nameless else []
    if doc is None or not rows:
        return []
    found = _asked_place(schema, doc, entry)
    if found is None:
        return []
    at, above, group = found
    mark = answer.mark_of(entry)
    mine: dict = {path[len(above):]: new for path, new in rows if _is_in(path, above, group)}
    if mine.get((), "") is None:
        mine = {(): None}                   # deleted here, whatever was edited before

    def texts(said: Any) -> dict:
        """What stands there with this value: {path below: text}."""
        if said is MISSING:
            return {}
        out = dict(_flat((), essence(at.node if group else answer.node_at(at), said)))
        things = {path[:n]: _THERE for path in out for n in range(len(path)) if is_item(path[:n])}
        return {**({(): _THERE} if isinstance(said, dict) else {}), **things, **out}

    def ours(c: Any) -> bool:
        if c.value is KEPT:                 # anything of it that was edited here, and still is
            now = _things(rel, raw)
            return any(new is not None and now.get((*above, *path)) == new
                       for path, new in mine.items())
        if isinstance(at.key, tuple) and isinstance(at.node, Map):      # a list of inputs
            return loose(loose(at.key[0])) in (mine.get((c.value,)) or "")
        said, was = texts(c.value), texts(mark.base)
        return bool(mine) and all(
            said.get(path) == new or said.get(path) == _THERE and new is not None
            for path, new in mine.items()) and all(
            any(path[:n] in mine for n in range(len(path) + 1))
            for path in said.keys() | was.keys()
            if _THERE not in (said.get(path), was.get(path)) and said.get(path) != was.get(path))
    return [c.key for c in nameless if ours(c)]


def is_about(rel: str, raw: bytes, entry: dict, path: tuple, pair: tuple = ()) -> bool:
    """Whether the question ``entry`` is about the place ``path``, as ``changes`` has it, or
    about something that is in. ``pair``: the two texts of it, for a channel that goes into the
    gauge that is asked about; without it a channel is about nothing else."""
    doc = _doc(raw)
    found = _asked_place(_schema(rel), doc, entry) if doc is not None else None
    if found is None:
        return False
    at, above, group = found
    one_input = isinstance(at.node, Map) and isinstance(at.key, tuple)      # a gauge's channel
    if pair and (one_input or isinstance(at.node, Keyed)) \
            and only_connects(path, pair, {at.key[0]}):
        return True
    return not one_input and _is_in(path, above, group)


def only_connects(path: tuple, pair: tuple, items: set) -> bool:
    """Whether a difference of ``changes`` is only that a channel goes into one of these
    ``items`` (ids) or does not, or comes out of one. Whoever deletes a gauge takes its channel
    off, and that is one thing for him. ``pair``: the two texts, None for nothing."""
    if path[:2] != ("layout", "routes") or len(path) != 3:
        return False
    made = _made_by(path[2])
    if made is not None and made[1] in items:
        return True
    try:                                    # (each entry of the list is a JSON text)
        a, b = ({s for s in map(str, map(json.loads, json.loads(text or "[]")))
                 if not items & {s, s.removeprefix("procin/"), s.partition("/")[0]}}
                for text in pair)
    except (ValueError, TypeError):         # no list of names: then it is a value
        return False
    return a == b


def _asked_place(schema: Any, doc: Any, entry: dict) -> "tuple | None":
    """(The place of a question, its path as ``facts`` writes it, the fields it has in common);
    None: it is not there. A group of fields and a route have no step of their own in a path."""
    try:
        at = answer.place(schema, doc, entry["field"])
    except answer.NotHere:
        return None
    above: tuple = ()
    up = at
    while up.up is not None:
        step: Any = up.key
        if isinstance(up.node, Keyed):
            above = (f"{step[1]} {step[0]}", *above)
        elif isinstance(step, str):
            above = (step, *above)
        up = up.up
    return at, above, at.key if isinstance(at.node, Record) and isinstance(at.key, tuple) else ()


def _is_in(path: tuple, above: tuple, group: tuple) -> bool:
    return path[:len(above)] == above and (
        not group or len(path) == len(above) or path[len(above)] in group)


_THERE = "there"                            # of a thing with parts: no JSON text
_NTH = re.compile(r"\d+ ")                  # an item of a list, in a path of ``facts``


def is_item(path: tuple) -> bool:
    """Whether a path of ``facts`` leads to an item of a list: a chart, a bookmark."""
    return bool(path) and bool(_NTH.match(str(path[-1])))


@functools.lru_cache(maxsize=32)
def _things(rel: str, raw: bytes) -> dict:
    """``facts``, and one entry more for each item of a list and for the file itself: the
    name it goes by."""
    out: dict = {(): "there"}
    for path, text in facts(rel, raw).items():
        for i in range(1, len(path) + 1):
            if is_item(path[:i]):
                out.setdefault(path[:i], str(path[i - 1]).partition(" ")[2])
                if path[i:] in (("title",), ("name",)):
                    out[path[:i]] = text
        out[path] = text
    return out


def value(docs: Files, rel: str, path: tuple) -> "str | None":
    """What stands at ``path`` (``changes``) in a file; None: nothing, or no file."""
    return _things(rel, docs[rel]).get(path) if rel in docs else None


def changes(before: Files, after: Files) -> dict:
    """``{(file, path): (old, new)}``: what somebody did, None for nothing. A chart, a
    bookmark, a channel or a layout that came or went is one entry, whatever is in it."""
    out = {}
    for rel in sorted(before.keys() | after.keys()):
        a, b = (_things(rel, t[rel]) if rel in t else {} for t in (before, after))
        whole = set()
        for path in sorted((k for k in a.keys() | b.keys() if a.get(k) != b.get(k)),
                           key=lambda p: (len(p), str(p))):
            if any(path[:n] in whole for n in range(len(path))):
                continue
            if path not in a or path not in b:
                whole.add(path)             # what is below came or went with it
            elif is_item(path):
                continue                    # its name differs, which is a value of its own
            out[rel, path] = a.get(path), b.get(path)
    return out


def taken_back(mine: list, docs: Files, files: Files) -> "tuple[list, list]":
    """What of our own published changes a record has undone.

    ``mine``: rows (file, path, value, the values it had before, when). A change is undone
    when the record (``docs``) and with it the merged folder (``files``) have one of those
    older values again, or no longer have the thing that was added. Somebody had not seen the
    change, or an old screen of a 1.4.x was saved, or somebody meant it. The record does not
    say which, so nothing is repaired: the bench only notes it down.

    -> (the rows still in force, the undone ones as (file, path, value, what is there now)).
    A row whose value is simply another one by now, an ordinary next edit, is in neither; but if
    the question about the two can only come by git, later, it stays, to know ours again then
    (``typed_here``), and nothing undoes it any more. Nor is the channel of a gauge that is there
    again itself among them: that is one change to a person."""
    left, undone = [], []
    for row in mine:
        rel, path, new, was, _at = row
        said = value(docs, rel, path)
        if path and new is None and rel not in docs:
            continue                        # the layout has gone, and that with it
        there = is_item(path) and said is not None and new is not None    # by any name
        if said == new or there:
            left.append(row)
        elif (is_item(path) or said in was) and value(files, rel, path) == said:
            undone.append((rel, path, new, said))
        elif not is_layout(rel):            # (a record has the questions of layouts only)
            left.append([rel, path, new, [], _at])
    things: dict = {}
    for rel, path, *_ in filter(lambda u: is_item(u[1]), undone):
        things.setdefault(rel, set()).add(path[-1].partition(" ")[2])
    return left, [u for u in undone if not only_connects(u[1], u[2:], things.get(u[0], set()))]
