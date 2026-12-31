"""The merge of a file's bytes, and which file is what.

``classify`` looks a path up in the table (table.py); ``merge_file`` parses the three
versions of a typed file, merges them and writes them back as the app writes that file.
What is not a typed file (a document, a picture) the caller merges its own way.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from posixpath import basename, splitext
from typing import Any

from . import conflicts, text
from .ids import Names, renumbered
from .merge3 import Side, _Merge, merge3, open_conflicts
from .text import same
from .types import WHOLE, Keyed, Map, Node, Record, pick, same_document

#: the kinds of files: how a change on both sides is handled
TYPED = "typed"                 # JSON with a schema: merged here
DOCUMENT = "document"           # text people write
CODE = "code"                   # never merged by itself
REGENERABLE = "regenerable"     # made by the app from something else: the newer one
MANAGED = "managed"             # text the app keeps a block of (.gitignore)
BYTES = "bytes"                 # anything else


@dataclass(frozen=True, eq=False)
class Kind:
    """A row of the table. For a typed file also its ``schema`` and how the app writes
    it: ``indent``, ``sort_keys`` (every object sorted: the schema's order is not used)
    and ``final_newline``. ``label``: what a person calls such a file ("Channel names");
    ``{}`` in it is the file's name (``Layout "{}"``).
    ``empty``: for a file that reads the same when it is not there, what no file means
    (``{"names": {}}``). Then nobody is asked whether such a file is to be deleted, and
    a merge that leaves nothing in it deletes it."""
    name: str
    schema: "Node | None" = None
    label: str = ""
    indent: int = 2
    sort_keys: bool = False
    final_newline: bool = False
    empty: "dict | None" = None


Table = Iterable[tuple[str, Kind]]


def classify(relpath: str, table: "Table | None" = None) -> Kind:
    """What the file at ``relpath`` ("/" between folders, on every system) is: the
    first row whose pattern matches. In a pattern ``*`` stays within one folder and
    ``**`` does not. A path without a row is BYTES."""
    if table is None:
        from .table import TABLE
        table = TABLE
    return next((kind for glob, kind in table if matches(glob, relpath)), _OTHER)


_OTHER = Kind(BYTES)


def matches(glob: str, relpath: str) -> bool:
    return _pattern(glob).fullmatch(relpath) is not None


@functools.lru_cache(maxsize=256)
def _pattern(glob: str) -> "re.Pattern[str]":
    parts = re.split(r"(\*\*/|\*\*|\*)", glob)
    wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    return re.compile("".join(wild.get(p) or re.escape(p) for p in parts), re.DOTALL)


@dataclass(frozen=True)
class Aside:
    """A version that could not be read: its bytes, for the caller to keep."""
    side: Side
    data: bytes
    why: str


@dataclass(frozen=True)
class FileMerge:
    """``merged`` False: not a typed file, or neither side of it can be read; then the
    caller decides, and nothing else here means anything. ``data`` None: the file is
    deleted. ``renamed``: as in ``Merged`` (merge3.py)."""
    kind: Kind
    merged: bool
    data: "bytes | None" = None
    conflicts: list = field(default_factory=list)
    aside: "tuple[Aside, ...]" = ()
    renamed: "tuple[Names, Names, Names]" = ({}, {}, {})


@dataclass(frozen=True)
class _Version:
    """One of the three versions: ``doc`` None when it is absent or cannot be read,
    and then ``why`` says why."""
    data: "bytes | None"
    doc: "dict | None"
    why: str

    @classmethod
    def of(cls, data: "bytes | None") -> "_Version":
        return cls(data, *((None, "") if data is None else text.read(data)))


def merge_file(relpath: str, base: "bytes | None", ours: "bytes | None",
               theirs: "bytes | None", sides: "tuple[Side, Side]",
               table: "Table | None" = None) -> FileMerge:
    """Merge one file; None is a version that is not there. A file only one side
    changed comes back as that side wrote it, to the byte. A side that cannot be read
    loses against one that can (or that deleted the file), and its bytes are handed
    back in ``aside``."""
    kind = classify(relpath, table)
    schema = kind.schema
    if kind.name != TYPED or schema is None:
        return FileMerge(kind, False)
    b, o, t = map(_Version.of, (base, ours, theirs))

    def as_written(v: _Version) -> FileMerge:
        found = open_conflicts(schema, v.doc) if conflicts.entries(v.doc) else []
        return FileMerge(kind, True, v.data, found, renamed=renumbered(
            schema, tuple(w.doc or {} for w in (b, o, t)), sides))
    if ours == theirs:
        return as_written(o)
    for mine, other in ((o, t), (t, o)):
        # One side changed the file. A side that broke it does not count as that, as
        # long as the version it broke can be read.
        if other.data == base and (not mine.why or other.why or base is None):
            return as_written(mine)
    broken = [Aside(side, v.data or b"", v.why)
              for v, side in zip((o, t), sides, strict=True) if v.why]
    if len(broken) == 2:
        return FileMerge(kind, False)
    if broken:
        return replace(as_written(t if o.why else o), aside=tuple(broken))
    idle = [b.doc is not None and same_document(schema, v.doc, b.doc) for v in (o, t)]
    if idle[0] != idle[1]:              # one side only laid the file out differently
        return as_written(t if idle[0] else o)
    docs = [kind.empty if v.data is None else v.doc or {} for v in (b, o, t)]
    got = merge3(schema, docs[0], docs[1], docs[2], sides,
                 title=(kind.label or 'File "{}"').replace("{}", _stem(relpath)))
    if got.value is None or kind.empty is not None and same(got.value, kind.empty):
        return FileMerge(kind, True, renamed=got.renamed)
    windows = all(text.crlf(v.data) for v in (o, t) if v.data is not None)
    return FileMerge(kind, True, dump(kind, got.value, crlf=windows), got.conflicts,
                     renamed=got.renamed)


def _stem(relpath: str) -> str:
    return splitext(basename(relpath))[0]


# --- the bytes -------------------------------------------------------------------------

def dump(kind: Kind, value: dict, *, crlf: bool = False) -> bytes:
    """The document as the app writes such a file."""
    tidy = text.Ordered(value) if kind.sort_keys else _tidy(kind.schema or WHOLE, value)
    out = text.dumps(tidy, indent=kind.indent) + ("\n" if kind.final_newline else "")
    return (out.replace("\n", "\r\n") if crlf else out).encode("ascii")


def _tidy(node: Node, value: Any) -> Any:
    """``value`` with the keys of every object in the order they are written in."""
    node = pick(node, value)
    if isinstance(node, Record):
        return {k: text.Ordered(v, conflicts.ORDER) if k == conflicts.KEY
                else _tidy(node.node_of(k), v) for k, v in node.arranged(value).items()}
    if isinstance(node, Map):
        keys = value if node.ordered else sorted(value)
        return {k: _tidy(node.item, value[k]) for k in keys}
    if isinstance(node, Keyed):
        return [_tidy(node.item, v) for v in value]
    return text.Ordered(value, getattr(node, "order", ()))


def completed(relpath: str, base: "bytes | None", new: "bytes | None", side: Side) -> "bytes | None":
    """``new`` with what an older ferroDAC cannot know and so left out since ``base`` (theme,
    panel order, open questions). ``merge_file`` gives a file that only one side changed back as
    it is; this one goes through the walk itself."""
    kind = classify(relpath)
    if kind.schema is None or base is None or new is None:
        return new
    b, n = (text.read(raw)[0] for raw in (base, new))
    if b is None or n is None:
        return new
    got = _Merge(kind.schema, (Side(), side), kind.label).run(b, b, n)
    return new if same(got.value, n) else dump(kind, got.value, crlf=text.crlf(new))
