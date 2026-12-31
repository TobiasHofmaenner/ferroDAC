"""What a sync has to tell the user, in sentences (DESIGN §8.2, "After the merge"). No Qt.

Only what he may have to do something about, or would wonder about: that files arrived and were
merged is the normal case. The details are in the message of the merge (History) and in the log.
"""
from __future__ import annotations

import json
import os

from ..core.gitput import PROCEDURES
from ..core.projectgit import SyncResult

NAMED = 3                       # so many files or procedures are named, the others counted


def news(res: SyncResult, folder: str, told: "set | None" = None) -> list:
    """The sentences about ``res``, of the project in ``folder``. ``told``: what of it lasts and
    was said already, for example that a file is held open. It is said once, and ``told`` is
    brought up to date."""
    told = set() if told is None else told
    return [*res.notes, *_copies(res.copies), *_asked(res.asked), *_aside(res.aside),
            *_switched_off(res.switch_off, folder), *_missing(res.missing),
            *_renumbered(res.renamed), *_behind(res, told)]


def _copies(copies: list) -> list:
    """One is told in full. Of more there is one sentence, with no names of copies: a status bar
    has a single line, and they are all in the same folder."""
    out = []
    for own in (True, False):
        rows = [c for c in copies if (c[2] is None) == own]
        if len(rows) == 1:
            out.append(_copy(*rows[0]))
        elif rows:
            files = some([rel for rel, *_ in rows])
            out.append(f"There were other versions of {files} already. They stay; this PC's are in "
                       "conflicts/." if own else f"Both sides had changed {files}. This PC's "
                       "versions stay; the others are in conflicts/.")
    return out


def _copy(rel: str, copy: str, whose: "str | None") -> str:
    if whose is None:                               # a first sync, or this one was deleted there
        return f"There was another version of {rel} already. It stays; this PC's is in {copy}."
    if not whose:                                   # written while the merge was made
        return (f"{rel} was changed here and by others in the same moment. This PC's version "
                f"stays; the other one is in {copy}.")
    return (f"Both sides had changed {rel}. This PC's version stays; the one from {whose} is in "
            f"{copy}.")


def _asked(asked: list) -> list:
    files: dict = {}
    for rel, what in asked:
        files.setdefault(rel, []).append(what)
    if len(files) > 1:                              # (one line, as above)
        return [f"In {some([_called(rel) for rel in files])} both sides had changed the same "
                "values. One of each is in force, the others are kept."]
    return [f"In {_called(rel)} both sides had changed: {some(what)}. One value is in force, the "
            "other is kept." for rel, what in files.items()]


def _aside(aside: list) -> list:
    return [f"A damaged version of {rel} was set aside: {path}." for rel, path, _why in aside]


def _switched_off(ids: list, folder: str) -> list:
    if not ids:
        return []
    names = _names(folder)
    return [f"Procedure {names.get(i, i)} was changed by a sync and is switched off here. Look at "
            "it and switch it on again." for i in ids]


def _names(folder: str) -> dict:
    """{id: name} of the project's procedures."""
    try:
        with open(os.path.join(folder, *PROCEDURES.split("/")), encoding="utf-8-sig") as fh:
            doc = json.load(fh)
        rows = doc.get("instances") if isinstance(doc, dict) else doc
        return {str(e["id"]): e.get("name") or str(e["id"]) for e in rows or ()
                if isinstance(e, dict) and e.get("id")}
    except (OSError, ValueError, TypeError):
        return {}


def _missing(files: list) -> list:
    if not files:
        return []
    one = len(files) == 1
    return [f"{'A file was' if one else f'{len(files)} files were'} missing in the project's "
            f"folder, and nobody deleted {'it' if one else 'them'} in ferroDAC: {some(files)}. "
            f"{'It is' if one else 'They are'} put back."]


def _renumbered(renamed: dict) -> list:
    """Both sides had made something of the same name in a layout, and ours has another one now.
    Said where values are recorded under the name: nobody can tell afterwards whose they are."""
    return [f"In {_called(rel)} others had made {was}, too. This PC's is {now} now; what it has "
            f"recorded so far stays under {was}."
            for rel, spaces in renamed.items() for space, new in spaces.items()
            for was, now in new.items() if space != "panel"]


#: what lasts, by the kind of the note
_BEHIND = {
    "held": "{files} {is} open in another program, or write-protected. Everything else is "
            "synced; {this} {follow} as soon as that is over.",
    "failed": "{files} could not be replaced: {why}. Everything else is synced; {this} {follow} "
              "as soon as that works.",
    "name": "{files} cannot be stored on this PC under {that}. The others have {it}; {it} {is} "
            "not lost.",
    "twin": "{files}: this PC cannot tell the name from another file's, which differs only in "
            "upper and lower case. The others have both; nothing is lost. It comes when somebody "
            "who has both gives one of them another name.",
    "folder": "{files}: something else stands here where the file or its folder belongs. "
              "Everything else is synced; {this} {follow} when that is moved away.",
}


def _behind(res: SyncResult, told: set) -> list:
    now: dict = {}
    for rel, note in res.behind.items():
        if (note["kind"], rel) not in told:
            now.setdefault(_reason(rel, note), []).append(rel)
    out = []
    for (kind, why), new in now.items():
        if kind in _BEHIND:
            many = len(new) > 1
            out.append(_BEHIND[kind].format(
                files=some(new), why=why, it="they" if many else "it",
                **{"is": "are" if many else "is"},
                this="these files" if many else "this file",
                follow="follow" if many else "follows",
                that="these names" if many else "that name"))
    arrived = [rel for kind, rel in sorted(told) if kind == "held" and rel in res.pulled]
    told.clear()
    told.update((note["kind"], rel) for rel, note in res.behind.items())
    if arrived:
        out.append(f"{some(arrived)} {'are' if len(arrived) > 1 else 'is'} up to date now.")
    return out


def _reason(rel: str, note: dict) -> tuple:
    """(which sentence, what else it says). A file that "cannot be replaced" is open somewhere,
    as a rule. Where the disk says something else, that is what the user has to know."""
    kind, why = note["kind"], str(note.get("why") or "")
    if kind != "held" or not why or why.endswith("in another program"):
        return kind, ""
    return "failed", why.removeprefix(rel).lstrip(": ")


def _called(rel: str) -> str:
    if rel.startswith("layouts/") and rel.endswith(".json"):
        return f"layout {rel[len('layouts/'):-len('.json')]}"
    return {"project.json": "the project's settings", "sources.json": "the list of sources",
            "source_names.json": "the channel names", "source_colors.json": "the channel colours",
            PROCEDURES: "the procedures"}.get(rel, rel)


def some(names: list, most: int = NAMED) -> str:
    more = len(names) - most
    return ", ".join(map(str, names[:most])) + (f" and {more} more" if more > 0 else "")
