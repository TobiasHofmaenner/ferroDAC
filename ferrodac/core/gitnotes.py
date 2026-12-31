"""what the app notes about git in
``<folder>/.git/ferrodac/``. No git, no Qt; whoever deletes a project file imports it.

    merge.json   the journal of a merge that is going into the folder (gitput.py)
    behind.json  files in which the folder is behind the branch: another program holds them,
                 or this PC cannot have the name. {file: {"has": [mode, blob] the folder's file
                 was made from or null, "kind": "held" | "name" | "twin" | "folder", "why": text}}
    deleted/     one small file per project file that the app has deleted. What is gone without
                 such a mark is missing, not deleted: no commit and no record says so
"""
import hashlib
import json
import os
import time

FRESH = 60.0                # s: so long the two journals wait for each other


def path(folder: str, *name) -> str:
    return os.path.join(os.path.abspath(folder), ".git", "ferrodac", *name)


def at_work(journal: str) -> bool:
    """Whether another job (git's merge, a hub record) has just begun to change the folder: its
    journal is there, and not old. Two at a time lose nothing, each finds the other's files
    changed and merges them. But what one deletes the other can bring back. An old journal
    belongs to somebody who cannot go on now (a held file, no git, no hub): nobody waits."""
    try:
        return abs(time.time() - os.path.getmtime(journal)) < FRESH
    except OSError:
        return False


def behind(folder: str) -> dict:
    try:
        with open(path(folder, "behind.json"), encoding="utf-8") as fh:
            return {r: v for r, v in json.load(fh).items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def _mark(folder: str, rel: str) -> str:
    return path(folder, "deleted", hashlib.sha256(rel.encode("utf-8", "surrogateescape")).hexdigest()[:20])


def deleted(folder: str, *rels) -> None:
    """The app is about to delete these files, on purpose. (No git folder: nothing to note.)
    Raises nothing: at worst the file comes back."""
    try:
        if os.path.isdir(os.path.dirname(path(folder))):
            os.makedirs(path(folder, "deleted"), exist_ok=True)
            for rel in rels:
                with open(_mark(folder, rel), "wb") as fh:
                    fh.write(rel.encode("utf-8", "surrogateescape"))
    except OSError:
        pass


def marks(folder: str) -> "set | None":
    """The files that have a mark; None: this folder has never had marks (the first commit
    after the update makes the folder for them)."""
    out = set()
    try:
        for name in os.listdir(path(folder, "deleted")):
            with open(path(folder, "deleted", name), "rb") as fh:
                out.add(fh.read().decode("utf-8", "surrogateescape"))
    except FileNotFoundError:
        return out if out else None
    except OSError:
        pass
    return out


def unmark(folder: str, rels) -> None:
    for rel in rels:
        try:
            os.remove(_mark(folder, rel))
        except OSError:
            pass
