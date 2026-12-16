"""A project's channel colours (DESIGN §8.2, §8.5.13 Q-A5): channel key ->
``#rrggbb`` in the project's own file ``source_colors.json``, beside the channel
display names (``source_names.json``).

Why: up to 1.4.2 every bench coloured channels in the order its process first met
them, so "Pressure is blue" differed between benches and between restarts. The
colours are content of the project, like the names: every bench of the project
shows the same colour for a channel, and it stays the same.

Why a file of its own: it is not part of the hub record, so a record echo
(``apply_record``) never writes it and cannot wipe it. It reaches colleagues with
the folder (the automatic git sync; a conflict keeps this bench's copy, as for the
names). 1.4.2 and older ignore the file, and git carries it past them untouched.

Forward compatibility (a later version may store more): a write is a
read-modify-write that keeps every top-level key and every entry it does not
understand, and a file that exists but cannot be read as this format is never
rewritten. This module is not in the hub's import closure and changes nothing the
hub imports.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field

log = logging.getLogger("ferrodac")

FILE_NAME = "source_colors.json"

_HEX = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_warned: set = set()            # failures already reported (once per file and process)


def normalize(value) -> str:
    """``#rrggbb`` (lower case) for a ``#rgb``/``#rrggbb`` string, "" for anything
    else (a value this version cannot draw: kept in the file, never applied)."""
    if not isinstance(value, str):
        return ""
    v = value.strip()
    if not _HEX.fullmatch(v):
        return ""
    v = v.lower()
    if len(v) == 4:
        v = "#" + "".join(ch * 2 for ch in v[1:])
    return v


def path_of(project_path: str) -> str:
    return os.path.join(project_path, FILE_NAME)


@dataclass
class Colours:
    """What a project's colours file holds: ``colors`` the entries this version can
    draw (key -> ``#rrggbb``); ``doc`` the whole file as read (None when the file
    exists but is not readable as this format: then it is never rewritten)."""
    colors: dict = field(default_factory=dict)
    doc: dict | None = field(default_factory=dict)

    @property
    def writable(self) -> bool:
        return self.doc is not None


def read(project_path: str) -> Colours:
    """The project's channel colours ({} when it has none)."""
    path = path_of(project_path)
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return Colours()
    except (OSError, ValueError) as exc:          # unreadable, not UTF-8, not JSON
        _unreadable(path, str(exc))
        return Colours(doc=None)
    raw = doc.get("colors", {}) if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        _unreadable(path, "not a colours file of this version")
        return Colours(doc=None)
    _warned.discard(path)
    colors = {str(k): c for k, v in raw.items() if (c := normalize(v))}
    return Colours(colors=colors, doc=doc)


def _unreadable(path: str, why: str) -> None:
    if path not in _warned:
        _warned.add(path)
        log.warning("%s cannot be read (%s); the channel colours in it are left as "
                    "they are and not used", path, why)


def write(project_path: str, changes: dict, *, keep_existing: bool = False):
    """Give the channels in ``changes`` (key -> colour) their colours in the
    project's file, atomically, keeping everything else in it. With
    ``keep_existing`` a key the file already gives a colour keeps it (an automatic
    colour never replaces one a colleague or the user chose).

    Returns the file's ``Colours`` afterwards, or None when nothing could be
    written (the file is unreadable, or the folder refused the write: logged)."""
    cur = read(project_path)
    if cur.doc is None:
        return None
    doc = dict(cur.doc)
    raw = dict(doc.get("colors") or {})
    changed = False
    for key, value in changes.items():
        color = normalize(value)
        if not color or (keep_existing and key in raw):
            continue
        if raw.get(key) != color:
            raw[key] = color
            changed = True
    if not changed:
        return cur
    doc["colors"] = raw
    path = path_of(project_path)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)                     # atomic
    except OSError as exc:
        if "save:" + path not in _warned:          # once, not at every route change
            _warned.add("save:" + path)
            log.warning("project %s: could not save the channel colours: %s",
                        project_path, exc)
        return None
    _warned.discard("save:" + path)
    return read(project_path)


def has_git_remote(project_path: str) -> bool:
    """True when the project folder is a git repo whose config names a remote (a
    clone kept in step by hand), or when that cannot be told. Such a folder may
    have colleagues the app does not sync with, so it never writes the colours file
    there without being asked (a pull would conflict on it)."""
    try:
        with open(os.path.join(project_path, ".git", "config"),
                  encoding="utf-8", errors="replace") as fh:
            return any(ln.strip().startswith("[remote ") for ln in fh)
    except FileNotFoundError:
        return False
    except OSError:                               # .git is a file, unreadable: unsure
        return True
