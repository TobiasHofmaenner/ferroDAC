"""The file half of the doc write service (DESIGN §18.4 "The doc write is a GUI-thread
service with one writer per path"). Qt-free, so the procedure host can fall back to
it where QtWebEngine (and so ``ui/docs.py``) is not installed.

``write_doc_file(path, mutate)`` reads the ``.md`` (a missing file reads as ""),
applies ``mutate(text) -> (new_text, outcome)``, writes the result atomically (a
temporary sibling, then ``os.replace``, retried briefly when Windows refuses the
replace because another program holds the file open), and checks that the managed
block the outcome names is in the written file. It returns the outcome, or
``NOT_PLACED`` when the text could not be written or the block is not there.
"""

from __future__ import annotations

import logging
import os
import time
import uuid

from ..procedures import NOT_PLACED, docsection

log = logging.getLogger("ferrodac.procedures")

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


def write_text_atomic(path: str, text: str) -> None:
    """Write ``text`` to ``path`` via a temporary sibling and ``os.replace``; the
    replace is retried briefly on ``PermissionError`` (a Windows sharing violation).
    Line endings are written as given (``newline=""``)."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        replace_retrying(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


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
    text = read_text(path)
    new_text, outcome = mutate(text)
    if getattr(outcome, "action", None) == NOT_PLACED:
        return outcome                        # refused by docsection: keep its reason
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
