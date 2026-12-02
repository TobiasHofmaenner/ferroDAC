"""What every synced record kind shares: the merge rule and the durable file.

Tags, hub projects and samples are records merged across machines by id. They do
not share one model (projects are folders with hub side effects; tags and samples
are flat tables with durable tombstones), so only two pieces live here (DESIGN
§18.2, "Groundwork built 2026-12"):

* :func:`accepts` — the last-write-wins predicate every flat record table uses: a
  higher ``version`` wins, a lower one is stale, and at the same version a write is
  taken unless both sides are live (an idempotent re-send). A same-version
  tombstone therefore always lands, and so does a same-version live write over a
  tombstone.
* :class:`DurableJson` — a JSON file that is never lost to a bad write or a bad
  read: an unreadable file is moved aside to ``<path>.corrupt-<stamp>`` (and the
  contents restored from ``<path>.bak`` when that parses), a partly readable one is
  copied to ``<path>.partial-<stamp>``, the first save after a clean load keeps a
  ``<path>.bak``, and every save is a temp file, flushed and fsynced, then an
  atomic replace. Lifted unchanged from the app's tags.json machinery.

Qt-free, so the hub, the net layer and Qt-free stores can use it.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from typing import Any, Callable

log = logging.getLogger("ferrodac.records")

#: ``parse(raw) -> (value, n_loaded, bad_entries)``; raises ValueError when the
#: whole document is unusable (e.g. not a list).
Parser = Callable[[Any], "tuple[Any, int, list]"]


def accepts(cur_version: "int | None", cur_deleted: bool,
            new_version: int, new_deleted: bool) -> bool:
    """Whether an incoming write replaces the stored one (``cur_version`` None =
    nothing stored for that id). Stale (lower version) is refused; the same
    version is refused only when both are live (an idempotent re-send);
    everything else is taken."""
    if cur_version is None:
        return True
    if new_version < cur_version:
        return False
    return not (new_version == cur_version and not new_deleted and not cur_deleted)


def accepts_record(cur: Any, new: Any) -> bool:
    """:func:`accepts` for two record objects with ``version`` and ``deleted``
    (dataclasses or protobuf messages); ``cur`` None = nothing stored."""
    if cur is None:
        return True
    return accepts(int(cur.version), bool(cur.deleted),
                   int(new.version), bool(new.deleted))


def _list_parser(raw: Any) -> "tuple[Any, int, list]":
    if not isinstance(raw, list):
        raise ValueError(f"expected a list, not {type(raw).__name__}")
    return raw, len(raw), []


@dataclass
class LoadStatus:
    """What :meth:`DurableJson.load` found.

    ``state``: ``"missing"`` (no file), ``"clean"``, ``"partial"`` (some entries
    unreadable; they come back in the parser's value as the caller keeps them) or
    ``"corrupt"`` (the file was unreadable; ``restored`` says whether the value
    came from the ``.bak``). ``message`` is the user-facing text for a partial or
    corrupt load ("" otherwise); ``aside`` the ``.partial-``/``.corrupt-`` copy."""
    state: str
    message: str = ""
    n_loaded: int = 0
    n_bad: int = 0
    aside: "str | None" = None
    restored: bool = False

    @property
    def ok(self) -> bool:
        return self.state in ("missing", "clean")


class DurableJson:
    """One JSON document on disk, loaded and saved so it is never lost.

    ``label`` names the document in messages ("Tag catalog"), ``noun`` its
    entries ("tag"). ``on_save_error(path)`` is called inside the ``except``
    block of a failed save (so it may log with ``exc_info``); without it a
    failure is logged as a warning once per instance. Not thread-safe: one owner
    thread loads and saves."""

    def __init__(self, path: str, *, label: str = "Catalog", noun: str = "entry",
                 on_save_error: "Callable[[str], None] | None" = None):
        self.path = path
        self.label = label
        self.noun = noun
        self._on_save_error = on_save_error
        self.clean_load = False      # parsed cleanly → the first save keeps a .bak
        self.backed_up = False       # that once-per-instance .bak copy is done
        self.save_blocked = False    # an unreadable file could not be moved aside →
        #                              never save over it
        self._save_warned = False

    @staticmethod
    def aside_path(path: str, kind: str) -> str:
        """``<path>.<kind>-<YYYYmmddTHHMMSS>``, suffixed -1, -2… if it exists, so
        an earlier set-aside copy is never overwritten."""
        base = f"{path}.{kind}-{time.strftime('%Y%m%dT%H%M%S')}"
        out, i = base, 1
        while os.path.exists(out):
            out, i = f"{base}-{i}", i + 1
        return out

    # -- load ------------------------------------------------------------------
    def load(self, parse: "Parser | None" = None) -> "tuple[Any, LoadStatus]":
        """Read and parse the file. Returns ``(value, status)``; ``value`` is the
        parser's value (None when missing, or corrupt with no usable ``.bak``).

        * Missing: ``("missing")``, nothing touched.
        * Unreadable (I/O error, bad JSON, the parser's ValueError): the file is
          moved aside to ``.corrupt-<stamp>`` and the value restored from
          ``.bak`` when that parses. If the move fails, saving is blocked so the
          file is never overwritten.
        * Partly readable (the parser reports bad entries): a ``.partial-<stamp>``
          copy is taken.
        * Clean: the first :meth:`save` will back the file up to ``.bak``.
        """
        parse = parse or _list_parser
        path = self.path
        if not os.path.exists(path):
            return None, LoadStatus("missing")
        try:
            with open(path, encoding="utf-8") as fh:
                value, n, bad = parse(json.load(fh))
        except (OSError, ValueError, RecursionError) as exc:  # JSONDecodeError ⊂ ValueError
            return self._quarantine(parse, exc)
        if bad:
            aside = None
            try:
                aside = self.aside_path(path, "partial")
                shutil.copy2(path, aside)
                where = f"original copied to {os.path.basename(aside)}"
            except OSError as exc:
                aside = None
                where = f"could not copy the original: {exc}"
            return value, LoadStatus(
                "partial", f"{self.label} {path}: {n} loaded, {len(bad)} unreadable "
                           f"kept as-is ({where}).", n, len(bad), aside)
        self.clean_load = True
        return value, LoadStatus("clean", "", n, 0)

    def _quarantine(self, parse: Parser, err: Exception) -> "tuple[Any, LoadStatus]":
        """An unreadable file: move it aside (so no save can overwrite it),
        restore from ``.bak`` if that parses, and describe what happened."""
        path = self.path
        aside: "str | None" = self.aside_path(path, "corrupt")
        try:
            os.replace(path, aside)
            note = f"moved aside to {os.path.basename(aside)}"
        except OSError as exc:
            aside = None
            self.save_blocked = True           # it stays at `path`: never save over it
            note = (f"could not be moved aside ({exc}); {self.noun} autosave is off "
                    f"for this session so it is not overwritten")
        bak = path + ".bak"
        value, n, n_bad, restored_ok = None, 0, 0, False
        if os.path.exists(bak):
            try:
                with open(bak, encoding="utf-8") as fh:
                    value, n, bad = parse(json.load(fh))
                n_bad, restored_ok = len(bad), True
                restored = f"Restored {n} {self.noun}(s) from {os.path.basename(bak)}"
                if bad:
                    restored += f" ({len(bad)} unreadable kept as-is)"
            except (OSError, ValueError, RecursionError) as exc:
                restored = f"The backup {os.path.basename(bak)} is unreadable too ({exc})"
        else:
            restored = f"No {os.path.basename(bak)} to restore from"
        msg = f"{self.label} {path} is unreadable ({err}); {note}. {restored}."
        return value, LoadStatus("corrupt", msg, n, n_bad, aside, restored_ok)

    # -- save ------------------------------------------------------------------
    def save(self, data: Any) -> bool:
        """Write ``data`` durably: a temp file, flushed and fsynced, then an
        atomic replace. The first save after a clean load first copies the
        existing file to ``.bak``. Returns False when blocked or failed (each
        failure goes to ``on_save_error``)."""
        if self.save_blocked:
            return False
        path = self.path
        if self.clean_load and not self.backed_up:
            self.backed_up = True
            try:
                if os.path.exists(path):
                    shutil.copy2(path, path + ".bak")
            except Exception:                          # noqa: BLE001 — reported
                self._save_failed()
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)                      # atomic
        except Exception:                              # noqa: BLE001 — reported
            self._save_failed()
            return False
        return True

    def _save_failed(self) -> None:
        if self._on_save_error is not None:
            self._on_save_error(self.path)
        elif not self._save_warned:
            self._save_warned = True
            log.warning("could not save %s to %s", self.label, self.path,
                        exc_info=True)
