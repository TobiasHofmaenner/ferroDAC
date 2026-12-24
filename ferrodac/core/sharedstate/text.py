"""JSON text: reading a file, comparing two values, and the bytes the app writes.

Nothing here recurses: a file may be nested deeper than what is left of Python's stack,
and a merge must not fail on it. Everything above this module descends only as deep as
a schema goes and hands whatever lies below to ``dumps``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from json.encoder import encode_basestring_ascii as _quote
from typing import Any

_END = object()
#: More levels than this and a file counts as broken. The app's own files have about ten.
#: Python's reader has a limit, too, but another one on every system; and written with
#: indentation, a small file nested a hundred thousand times takes gigabytes.
DEEPEST = 500
_SORTED = json.JSONEncoder(sort_keys=True, separators=(",", ":"))


class Ordered:
    """Marks a value for ``dumps``: the keys of every object in it come in ``order``,
    the others after them, sorted."""
    __slots__ = ("order", "value")

    def __init__(self, value: Any, order: tuple = ()):
        self.value, self.order = value, order


def read(data: bytes) -> "tuple[dict | None, str]":
    """``(object, "")``, or ``(None, why)`` for bytes that are not one JSON object:
    cut off, a text conflict marker in them, a list, not UTF-8. A byte order mark
    (Notepad) is read over."""
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except RecursionError:
        return None, _TOO_DEEP
    except ValueError as exc:           # JSONDecodeError and UnicodeDecodeError are ones
        return None, f"not readable as JSON: {exc}"
    if not isinstance(doc, dict):
        return None, "not a JSON object"
    return (None, _TOO_DEEP) if _too_deep(doc) else (doc, "")


_TOO_DEEP = "nested too deeply"


def _too_deep(doc: Any) -> bool:
    level = [doc]
    for _ in range(DEEPEST):
        level = [v for box in level for v in (box.values() if isinstance(box, dict) else box)
                 if isinstance(v, (dict, list))]
        if not level:
            return False
    return True


def crlf(data: bytes) -> bool:
    """Whether every line of a file ends the Windows way."""
    ends = data.count(b"\n")
    return ends > 0 and ends == data.count(b"\r\n")


def _scalar(v: Any) -> str:
    if isinstance(v, str):
        return _quote(v)
    if v is None or v is True or v is False:
        return "null" if v is None else "true" if v else "false"
    if isinstance(v, int):
        return int.__repr__(v)
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if v in (float("inf"), float("-inf")):
            return "Infinity" if v > 0 else "-Infinity"
        return float.__repr__(v)
    if isinstance(v, dict):
        return "{}"
    if isinstance(v, (list, tuple)):
        return "[]"
    raise TypeError(f"{type(v).__name__} is not a JSON value")


def _loose_scalar(v: Any) -> str:
    """As ``_scalar``, with 1.0 and 1 the same text: a float that went through one
    version's reader and another's writer is not an edit."""
    if isinstance(v, float) and v.is_integer() and abs(v) < 2 ** 53:
        return int.__repr__(int(v))
    return _scalar(v)


def dumps(value: Any, *, indent: "int | None" = None,
          scalar: Callable[[Any], str] = _scalar) -> str:
    """JSON text, as ``json.dumps`` writes it (non-ASCII escaped, NaN and Infinity as
    Python has them). Objects keep their key order, except inside ``Ordered``."""
    out: list[str] = []
    frames: list = []                   # (iterator, closing bracket, order or None)
    colon = ":" if indent is None else ": "
    order = None                        # {key: rank} inside an Ordered
    while True:
        if isinstance(value, Ordered):
            order = {k: i for i, k in enumerate(value.order)}
            value = value.value
        if isinstance(value, dict) and value:
            items = value.items()
            if order is not None:
                rank, last = order.get, len(order)
                items = sorted(items, key=lambda kv: (rank(kv[0], last), kv[0]))
            frames.append((iter(items), "}", order))
            out.append("{")
        elif isinstance(value, (list, tuple)) and value:
            frames.append((iter(value), "]", order))
            out.append("[")
        else:
            out.append(scalar(value))
        while frames:
            it, close, order = frames[-1]
            nxt: Any = next(it, _END)
            if nxt is _END:
                frames.pop()
                if indent is not None:
                    out.append("\n" + " " * (indent * len(frames)))
                out.append(close)
                continue
            if out[-1] not in ("{", "["):
                out.append(",")
            if indent is not None:
                out.append("\n" + " " * (indent * len(frames)))
            if close == "}":
                key, value = nxt
                out.append(_quote(key) + colon)
            else:
                value = nxt
            break
        else:
            return "".join(out)


def strict(value: Any) -> str:
    """The value as compact text with sorted keys: equal texts, the same content."""
    try:                                # the C encoder: about 30 times faster
        return _SORTED.encode(value)
    except RecursionError:
        return dumps(Ordered(value))


def loose(value: Any) -> str:
    """As ``strict``, with 1 and 1.0 the same."""
    return dumps(Ordered(value), scalar=_loose_scalar) \
        if isinstance(value, (dict, list)) else _loose_scalar(value)


def same(a: Any, b: Any, how: Callable[[Any], str] = strict) -> bool:
    """Whether two values are the same content (``how``: ``strict`` or ``loose``).
    Python's ``==`` will not do: ``True == 1``, ``nan != nan``, and it recurses."""
    if a is b:
        return True
    if type(a) is type(b) and isinstance(a, (str, int, bool)):
        return a == b
    if isinstance(a, str) or isinstance(b, str) or a is None or b is None:
        return False
    return strict(a) == strict(b) or how is not strict and how(a) == how(b)
