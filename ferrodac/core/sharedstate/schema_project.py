"""The project's own files, as 1.4.0 to 1.4.6 write them: ``project.json``,
``sources.json``, ``source_names.json`` (``core/projects.py``) and
``source_colors.json`` (``core/channelcolors.py``).

The first two are also what a hub record brings (``Project.to_record``), next to the
layouts. ``in_record=False`` is what it cannot say. Where it says "empty" by leaving
something out (the description, all bookmarks, all channels), whoever turns a record
into a document has to write the empty value: here a missing field is one nobody said
anything about. ``record_document`` in tests/test_sharedstate_records.py does it.
"""

from __future__ import annotations

from typing import Any

from .files import TYPED, Kind
from .types import (
    REST,
    Keyed,
    Map,
    Record,
    Silent,
    Value,
    highest,
    lowest,
    newer_wins,
    titled,
)


def _there(base: Any, older: Any, newer: Any) -> Any:
    """A text that is there counts more than none; of two, the newer change."""
    texts = [v for v in (older, newer) if isinstance(v, str) and v]
    return newer_wins(base, older, newer) if len(texts) != 1 else texts[0]


def _first(base: Any, older: Any, newer: Any) -> Any:
    """What it was from the start: nobody changes it."""
    return next((v for v in (base, older, newer) if isinstance(v, str) and v), newer)


# --- project.json ----------------------------------------------------------------------

BOOKMARKS = Keyed("name", Record({
    "name": Value(),
    "t0": Value(),
    "t1": Value(),
    REST: Value(in_record=False),
}, together={"start and end": ("t0", "t1")}), label="Bookmarks",
    name=titled("Bookmark", "name"))

PROJECT = Record({
    "ferrodac_project": Silent(highest, why="the format number: a newer writer raises it"),
    "id": Silent(_first, why="the identity of the project: nobody changes it"),
    "name": Value("Project name"),
    "description": Value("Project description", default=""),
    "origin_id": Silent(_there, in_record=False, why="no version writes anything but \"\""),
    # Never more than the higher of the two sides: a bench whose file is ahead of the hub
    # takes the hub's record for an old one, and publishes its own content over it.
    "version": Silent(highest, why="how many records of the project the hub has had"),
    "git_remote": Silent(_there, why=(
        "the address of the shared repository, which the hub hands out. 1.4.0 empties it "
        "by itself when a record comes without one")),
    "created": Silent(lowest, why="a time nobody changes"),
    "favorites": Record({
        "sources": Value(in_record=False),      # written empty, and never read (1.4.6)
        "windows": BOOKMARKS,
        REST: Value(in_record=False),
    }),
    "filters": Value(in_record=False),          # the same
    # one value: of two halves the campaign could end before it starts
    "span": Value("Campaign start and end", order=("t0", "t1")),
    REST: Value(in_record=False),
    "modified": Silent(highest, in_record=False, why=(
        "when that bench last saved the file, which every applied record does as well")),
})

# --- sources.json ----------------------------------------------------------------------


def _where(key: str) -> str:
    """``ch1 of instrument a0000000`` for a channel key: all that these files say."""
    device, slash, channel = key.partition("/")
    return f"{channel} of instrument {device[:8]}" if slash and len(device) >= 32 else key


SOURCES = Record({
    "sources": Keyed("key", Record({
        "key": Value(),
        REST: Value(in_record=False),
    }), label="Channels of the project", name=lambda c: f"Channel {_where(c['key'])}"
        if isinstance(c.get("key"), str) else "", empty_is_all=True),
    REST: Value(in_record=False),
})

# --- source_names.json, source_colors.json ------------------------------------------------


def _named_channel(key: str, docs: tuple) -> str:
    """The channel by the name it had, if it had one: only the key says which one it is."""
    names = docs[0].get("names") if docs else None
    was = names.get(key) if isinstance(names, dict) else None
    return f'Name of channel "{was}" ({_where(key)})' if isinstance(was, str) and was \
        else f"Name of channel {_where(key)}"


NAMES = Record({"names": Map(Value(), name=_named_channel), REST: Value()})

# The app gives every channel that is shown its colour by itself, and a colour does not
# say whether a person chose it. So asking would mostly be about edits nobody made. The
# rule is the one of 1.4.3 (channelcolors.merge3), key by key, but for the same channel
# the newer change counts, where there it was the bench that merged.
COLORS = Record({
    "colors": Map(Silent(newer_wins, why=(
        "the app sets most colours by itself, and one can be picked again"))),
    REST: Value(),
})

PROJECT_KIND = Kind(TYPED, PROJECT, "Project settings")
SOURCES_KIND = Kind(TYPED, SOURCES, "Channel list", empty={"sources": []})
NAMES_KIND = Kind(TYPED, NAMES, "Channel names", empty={"names": {}})
COLORS_KIND = Kind(TYPED, COLORS, "Channel colours", sort_keys=True, final_newline=True,
                   empty={"colors": {}})
