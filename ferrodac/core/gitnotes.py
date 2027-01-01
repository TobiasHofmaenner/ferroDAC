"""What ferroDAC notes about a project folder in ``<folder>/.git/ferrodac/``, and what follows
from it for files that are gone. Only files: no git and no Qt, so whoever deletes a project
file can import it.

    merge.json   the journal of a merge that is going into the folder (gitput.py)
    behind.json  the files in which the folder is not where the branch is:
                 {file: {"kind", "why" (for the user), "has": [mode, id] of the version that
                 the folder's file was made from, null when there was none}}
                   held     another program has it open
                   name     this PC cannot have a file of that name
                   twin     "main.json", and here "Main.json" is the same file
                   folder   something else stands where it or its folder belongs
                   missing  it is gone, and nobody has deleted it (``missing``)
    deleted/     one small file per project file that ferroDAC has deleted, a "mark"

(``backup.json`` in the same folder belongs to the backup, projectgit.py.)
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from collections.abc import Iterable

from .sharedstate.files import MANAGED, TYPED, classify

FRESH = 60.0                # s; an older journal belongs to somebody who cannot go on

# git takes every file that is gone for deleted, and a commit then deletes it for everybody.
# But a virus scanner, a full disk or a slip in the file manager also makes files disappear.
# The project's own files (layouts, settings) only ferroDAC deletes, and it notes that. People
# delete the others with other programs, too. So these count as deleted, unless a whole lot is
# gone at the same time:
AT_ONCE = 5                 # so many of one folder of the project, and nothing is in it now
SHARE = 0.5                 # or more than this part of all files (and no fewer than AT_ONCE);
#                             or, however few there were, all that people had in the project


def path(folder: str, *name: str) -> str:
    return os.path.join(os.path.abspath(folder), ".git", "ferrodac", *name)


def at_work(journal: str) -> bool:
    """Whether another job has just begun to change the files of the folder: its journal is
    there, and not old. git's merge and a hub record wait for each other that way. Two at a time
    would not lose anything, each finds the other's files changed and merges them, but one could
    bring back what the other has deleted. Nobody waits for an old journal: its owner cannot go
    on now (a file is held, there is no git, no hub), and that may last."""
    try:
        return abs(time.time() - os.path.getmtime(journal)) < FRESH
    except OSError:
        return False


def behind(folder: str) -> dict:
    """``behind.json``, {} when there is none."""
    try:
        with open(path(folder, "behind.json"), encoding="utf-8") as fh:
            notes = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {rel: n for rel, n in notes.items() if isinstance(n, dict) and {"kind", "why", "has"}
            <= n.keys()} if isinstance(notes, dict) else {}


# --- the marks ---------------------------------------------------------------------------------

def _mark(folder: str, rel: str) -> str:
    # (a file name is not always one that can stand inside another path)
    return path(folder, "deleted",
                hashlib.sha256(rel.encode("utf-8", "surrogateescape")).hexdigest()[:20])


def deleted(folder: str, *rels: str) -> None:
    """ferroDAC is about to delete these project files ("/" between folders). To be called
    before that, and in the same hold of the folder's lock (projectlock.py): a commit tidies up
    marks of files that are there. Raises nothing: at worst the file comes back. A folder without
    git needs no marks."""
    try:
        if os.path.isdir(os.path.join(folder, ".git")):
            os.makedirs(path(folder, "deleted"), exist_ok=True)
            for rel in rels:
                with open(_mark(folder, rel), "wb") as fh:
                    fh.write(rel.encode("utf-8", "surrogateescape"))
    except OSError:
        pass


def marks(folder: str) -> "set | None":
    """The files with a mark. None: no version that makes marks has deleted or committed
    anything in this folder yet, so a missing mark means nothing."""
    out = set()
    try:
        for name in os.listdir(path(folder, "deleted")):
            try:
                with open(path(folder, "deleted", name), "rb") as fh:
                    out.add(fh.read().decode("utf-8", "surrogateescape"))
            except OSError:
                pass                        # tidied up just now
    except FileNotFoundError:
        return None
    except OSError:
        pass
    return out


def begin(folder: str) -> None:
    """From now on a missing mark means something (``marks``)."""
    os.makedirs(path(folder, "deleted"), exist_ok=True)


def unmark(folder: str, rels: Iterable) -> None:
    for rel in rels:
        try:
            os.remove(_mark(folder, rel))
        except OSError:
            pass


def missing(gone: set, meant: set, every: Iterable, new: Iterable = ()) -> set:
    """Those of the files ``gone`` from the folder that nobody has deleted. ``meant``: what
    is gone on purpose, by a mark or because it now has another name. ``every``: all files of
    the last commit; ``new``: those that have come since."""
    rest = {r for r in gone - meant if not r.startswith("conflicts/")}
    own = {r for r in rest if classify(r).name == TYPED}
    rest -= own
    every = set(every)
    here = (every | set(new)) - gone
    if all(classify(r).name in (TYPED, MANAGED) or r.startswith("conflicts/") for r in here) \
            or len(rest) >= AT_ONCE and len(rest) > SHARE * len(every):
        return own | rest
    in_use, folders = {r.partition("/")[0] for r in here if "/" in r}, defaultdict(set)
    for rel in rest:
        top, inside, _name = rel.partition("/")
        if inside and top not in in_use:
            folders[top].add(rel)
    return own.union(*(files for files in folders.values() if len(files) >= AT_ONCE))
