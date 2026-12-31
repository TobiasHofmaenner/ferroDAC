"""How the app writes a document. Qt-free, so the procedure host can use it where
QtWebEngine (and so ``ui/docs.py``) is not installed.

``save_text(path, base, text)`` is the editor's save. An editor writes its whole text.
But the file may have got lines since the editor read it: by git, from a colleague, or
from another program. So a save says from which text it was made, and those lines stay.

``write_doc_file(path, mutate)`` is the file half of the doc write service (DESIGN §18.4
"The doc write is a GUI-thread service with one writer per path"): it reads the ``.md``
(a missing file reads as ""), applies ``mutate(text) -> (new_text, outcome)``, writes the
result atomically (a temporary sibling, then ``os.replace``, retried briefly when Windows
refuses the replace because another program holds the file open), and checks that the
managed block the outcome names is in the written file. It returns the outcome, or
``NOT_PLACED`` when the text could not be written or the block is not there.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
import uuid
from collections import Counter
from difflib import SequenceMatcher

from ..core.arrangement import has_git_remote
from ..core.projectlock import project_lock
from ..core.sharedstate import text3
from ..procedures import NOT_PLACED, docsection

log = logging.getLogger("ferrodac.procedures")

#: Where the editor and a colleague both added lines at one place, as at the end of a log:
#: True leaves all of them in, the colleague's first. False leaves the editor's in, and the
#: colleague's version goes to ``conflicts/``.
KEEP_BOTH_ADDITIONS = False

REPLACE_RETRIES = 10          # a refused os.replace (Windows: file held open) …
REPLACE_PAUSE_S = 0.05        # … is retried this often, this far apart


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def replace_retrying(src: str, dst: str) -> None:
    """``os.replace(src, dst)``, retried briefly on ``PermissionError`` (Windows
    refuses to replace a file another program holds open without delete sharing —
    an editor or image viewer, a virus scan of the last write). Raises the last
    error once the retries are spent."""
    for attempt in range(REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == REPLACE_RETRIES - 1:
                raise
            time.sleep(REPLACE_PAUSE_S)


def write_text_atomic(path: str, text: str, flush: bool = True) -> None:
    """Write ``text`` to ``path`` via a temporary sibling and ``os.replace``; the
    replace is retried briefly on ``PermissionError`` (a Windows sharing violation).
    Line endings are written as given (``newline=""``). Without ``flush`` nobody waits
    for the disk, which can take a while during a recording: for the editor, whose next
    save is a second away."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        if flush:
            fh.flush()
            os.fsync(fh.fileno())
    try:
        replace_retrying(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# -- the editor's save -----------------------------------------------------------
def project_of(path: str) -> str:
    """The folder of the project a document is in; of any other document, its own."""
    folder = own = os.path.dirname(os.path.abspath(path))
    while not os.path.isfile(os.path.join(folder, "project.json")):
        folder, below = os.path.dirname(folder), folder
        if folder == below:
            return own
    return folder


def read_lines(path: str) -> "tuple[str, str] | None":
    """(the document as the editor has it, with ``\\n``; how its lines end in the file).
    None: there is no such file. Raises for one that is not text in UTF-8."""
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return None
    first = re.search("\r\n|\r|\n", raw)
    ends = os.linesep if first is None else "\r\n" if first[0] == "\r\n" else "\n"
    return re.sub("\r\n?", "\n", raw), ends


def save_text(path: str, base: str, text: str, joined: bool = False) -> "tuple[str, str]":
    """The editor's ``text``, made from ``base``, goes into the file, and what the file
    has got meanwhile stays in it. Returns the file's text now, and where the file's
    version went if the two changed the same lines: the editor's stay then, and the
    file's version goes to ``conflicts/`` of the project ("": there was no need).

    ``joined``: ``base`` is what a live session had when the editor joined it. The file
    may hold what the session does not know yet, as others worked on it without the
    session. So joining alone changes nothing in it: what the others did in the session
    comes by git, like all they do. Unless the file only is behind, or no git brings it."""
    folder = project_of(path)
    with project_lock(folder).brief():
        there = read_lines(path)
        if there is None:                  # new, or deleted meanwhile: it is still in use
            write_text_atomic(path, text.replace("\n", os.linesep), flush=False)
            return text, ""
        now, ends = there
        if joined and (text3.typed_further(text, now, "") or not has_git_remote(folder)):
            base = now
        out, gave_way = _taken_in(base, text, now)
        copy = _set_aside(folder, path) if gave_way else ""
        if out != now:
            write_text_atomic(path, out.replace("\n", ends), flush=False)
        return out, copy


def _taken_in(base: str, text: str, now: str) -> "tuple[str, bool]":
    """(``text`` with what the file has got since ``base``, whether some of that had to
    give way)."""
    if now == base:                                          # nearly always
        return text, False
    base, now = _own_lines(base, text, now)
    # (a last line without its end is still being typed. To a merge it would be another line)
    b, ours, theirs = (x + "\n" if x and x[-1] != "\n" else x for x in (base, text, now))
    out = text3.merge(b, ours, theirs)
    if out is None:
        for further, less in ((text, now), (now, text)):     # one is the other a moment later:
            if text3.typed_further(further, less, base):     # a live session on two benches
                return further, False
    if out is None and KEEP_BOTH_ADDITIONS:
        out = text3.merge(b, ours, theirs, both="theirs")
    if out is None:
        out = text3.merge(b, ours, theirs, favour_ours=True)
    if out is None or out == ours:                           # (None: too long to compare)
        out = text
    elif text[-1:] != "\n" != now[-1:]:
        out = out[:-1]
    known = {*base.split("\n"), *out.split("\n")}
    return out, any(line.strip() and line not in known for line in now.split("\n"))


def _own_lines(base: str, text: str, now: str) -> "tuple[str, str]":
    """``base`` and ``now`` with the lines that only the editor has changed as they are in
    ``text``. For a merge, lines that touch are one change. So the colleague's line right
    below the one that is being typed would have to give way to it."""
    old, mine, theirs = (x.split("\n") for x in (base, text, now))
    once = {x for x, n in Counter(old).items() if n == 1} & {
        x for x, n in Counter(theirs).items() if n == 1}
    changed = {a: b for op, i, j, k, m in SequenceMatcher(None, old, mine).get_opcodes()
               if op == "replace" for a, b in zip(old[i:j], mine[k:m], strict=False) if a in once}
    return ("\n".join(changed.get(x, x) for x in old),
            "\n".join(changed.get(x, x) for x in theirs))


def _set_aside(folder: str, path: str) -> str:
    """Copy the document into ``conflicts/`` of its project; returns the copy's path. Its
    name says of what day it is, and by the content which one: one version, one copy."""
    with open(path, "rb") as fh:
        raw = fh.read()
    which = hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()
    where, name = os.path.split(os.path.relpath(path, folder))
    where = re.sub(r"^conflicts(?=$|[\\/])", "", where).strip("\\/")       # of a copy: not deeper
    stem, ext = os.path.splitext(name)
    stem = re.sub(r" \([^()]{1,60} \d{4}-\d\d-\d\d [0-9a-f]{8}\)", "", stem) or stem
    tail = f" (on disk {time.strftime('%Y-%m-%d', time.gmtime())} {which[:8]}){ext}"
    room = 150 - len(os.fsencode(os.path.join("conflicts", where, tail)))
    stem = os.fsencode(re.sub(r'[<>:"\\|?*\x00-\x1f]+', "-", stem))[:max(room, 8)]
    copy = os.path.join(folder, "conflicts", where, stem.decode("utf-8", "ignore") + tail)
    if not os.path.exists(copy):
        os.makedirs(os.path.dirname(copy), exist_ok=True)
        tmp = f"{copy}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(raw)
        replace_retrying(tmp, copy)
    return copy


# -- the doc write service's half --------------------------------------------------
def block_id_of(outcome) -> str:
    return str(getattr(outcome, "block_id", "") or "")


def placed(text: str, outcome) -> bool:
    """Is the block ``outcome`` names present in ``text``? An outcome without a block
    id (a caller's own mutate) counts as placed."""
    bid = block_id_of(outcome)
    return not bid or docsection.find_block(text, bid) is not None


def write_doc_file(path: str, mutate):
    """Read, ``mutate``, write atomically, verify. Returns the outcome or NOT_PLACED.
    An exception from ``mutate`` propagates (the run reports it)."""
    with project_lock(project_of(path)).brief():      # (git may bring a new one just now)
        text = read_text(path)
        new_text, outcome = mutate(text)
        if getattr(outcome, "action", None) == NOT_PLACED:
            return outcome                    # refused by docsection: keep its reason
        if new_text != text:
            try:
                write_text_atomic(path, new_text)
            except OSError:
                log.warning("procedures: could not write the doc %s", path, exc_info=True)
                return NOT_PLACED
    try:
        written = read_text(path)
    except OSError:
        log.warning("procedures: could not read back the doc %s", path, exc_info=True)
        return NOT_PLACED
    return outcome if placed(written, outcome) else NOT_PLACED
