"""JsonRecordTable — one durable, LWW-merged, watched record table on the hub.

Tags (DESIGN §7.3) and samples (§18.2) are flat tables of protobuf records keyed by
id, merged last-write-wins on ``version`` (``ferrodac.core.recordkind.accepts``)
with tombstones kept so deletes propagate, persisted to a JSON file and fanned out
to Watch streams. The table owns all of that, once (§18.2 "Groundwork built
2026-12"); the Hub holds one table per kind and adds only kind-specific policy
(id validation, which fields a tombstone carries).

The loader is **rollback-safe**, so a hub rolled back to an older version (or rolled
forward again) never truncates the file:

* every entry is parsed on its own with ``ignore_unknown_fields=True`` — a field a
  newer hub wrote does not make the entry unreadable;
* the raw dict of every loaded record is kept and written back unchanged while the
  record is untouched, so fields this version does not know survive a flush;
* an entry that still cannot be parsed is kept verbatim and re-emitted on every
  flush;
* when the document itself cannot be read (I/O error, bad JSON, not a list — e.g.
  torn by a power loss) it is **moved aside** to ``<path>.corrupt-<stamp>``
  (like the client's ``DurableJson``) and the table starts empty with persistence
  ON, so the hub recovers by itself and the unreadable bytes are kept for an
  operator. Only when that move fails is the load marked **partial**, and the
  table then **refuses to flush** for the life of the process — a later write must
  never replace the unreadable file with the subset in RAM. Each case is logged at
  WARNING/ERROR with the path.

Every flush is durable: a temp file, flushed and fsynced, an atomic replace, then
the directory fsynced (where the platform allows), so a power loss leaves either
the old or the new file, never an empty or torn one.

``keep_copy_once(suffix, too_late=…)`` copies the file once to ``<path><suffix>``
(the ``tags.json.pre-refs`` backup taken at the first start of the refs-aware hub),
and never once the file already holds entries only the new version writes.
Pure asyncio + file I/O on the hub's single event loop; not thread-safe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from typing import Any, Callable

from google.protobuf import json_format

from ferrodac.core.recordkind import DurableJson, accepts_record

log = logging.getLogger("hub.records")

# Cap on a RELIABLE watcher queue (tags / samples / projects / prompts). These
# channels must not drop an event silently (a missed delete or close would desync the
# viewer for good), but a viewer that stops reading must not grow the hub's memory
# without bound either.
RELIABLE_WATCH_MAX = 10_000

ADDED, UPDATED, REMOVED = "ADDED", "UPDATED", "REMOVED"


def offer_reliable(q: "asyncio.Queue", item: Any) -> None:
    """Non-blocking enqueue onto a RELIABLE watcher queue; never raises. On overflow
    the whole backlog is discarded and the ``None`` sentinel enqueued instead: the
    watch stream that meets it ends with RESOURCE_EXHAUSTED, and the client reconnects
    and re-receives the full snapshot (tags/samples/projects include tombstones; the
    prompt snapshot holds only OPEN prompts, so a close lost here is not repaired — see
    WatchPrompts). Unlike a lossy offer, nothing is ever dropped silently."""
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        while True:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            q.put_nowait(None)
        except asyncio.QueueFull:                # unreachable: the queue was just drained
            pass


def _fsync_dir(folder: str) -> None:
    """fsync a directory so a rename in it survives a power loss. POSIX only:
    Windows cannot open a directory for fsync (NTFS journals the rename)."""
    if os.name != "posix":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:              # silent-ok: best effort; the file itself is fsynced
        return
    try:
        os.fsync(fd)
    except OSError:              # silent-ok: some filesystems refuse a directory fsync
        pass
    finally:
        os.close(fd)


class JsonRecordTable:
    """A table of ``pb_type`` records keyed by ``id_field``, persisted at ``path``
    (None = in memory only).

    ``make_event(etype, record)`` builds the watch event for ``etype`` (``"ADDED"``,
    ``"UPDATED"`` or ``"REMOVED"``); without it the watchers get ``(etype, record)``
    tuples. ``flush_delay`` coalesces a burst of writes into one file write when an
    event loop is running (without one, every change flushes at once)."""

    def __init__(self, name: str, pb_type: Any, path: "str | None",
                 id_field: str = "id", *,
                 make_event: "Callable[[str, Any], Any] | None" = None,
                 flush_delay: float = 1.0):
        self.name = name
        self.pb_type = pb_type
        self.path = path
        self.id_field = id_field
        self._make_event = make_event
        self._flush_delay = flush_delay
        self.records: dict[str, Any] = {}
        self.watchers: set = set()
        self.partial = False                 # unreadable AND not movable aside → no flush
        self._raw: dict[str, dict] = {}      # id -> the dict it was loaded from (untouched)
        self._unreadable: list = []          # entries kept verbatim for the next flush
        self._save_pending = False
        self._refusal_logged = False
        self.load()

    # -- persistence -------------------------------------------------------------
    def keep_copy_once(self, suffix: str, *,
                       too_late: "Callable[[dict], bool] | None" = None) -> "str | None":
        """Copy the file to ``<path><suffix>`` unless that copy exists already (or
        there is no file). Returns the copy's path when one was made. Call it before
        the first flush, i.e. right after construction (it looks at the entries as
        loaded).

        ``too_late(entry_dict)`` names an entry the copy must not contain (one only
        this version writes): when any loaded entry matches, no copy is made and a
        WARNING says so — a copy taken after the upgrade is no pre-upgrade file."""
        if not self.path or not os.path.isfile(self.path):
            return None
        dest = self.path + suffix
        if os.path.exists(dest):
            return None
        if too_late is not None:
            entries = list(self._raw.values()) + [d for d in self._unreadable
                                                  if isinstance(d, dict)]
            if any(too_late(d) for d in entries):
                log.warning("%s: no %s copy could be made — %s already holds entries "
                            "written by this version (the first start of this version "
                            "had no file to copy); to roll back, strip them instead "
                            "(see server/README.md)", self.name, dest, self.path)
                return None
        try:
            shutil.copy2(self.path, dest)
        except OSError as exc:
            log.warning("%s: could not keep a copy of %s at %s: %s",
                        self.name, self.path, dest, exc)
            return None
        log.info("%s: kept a copy of %s at %s (for a safe rollback)",
                 self.name, self.path, dest)
        return dest

    def load(self) -> None:
        """(Re)load from ``path``; see the module docstring for the rules."""
        self.records, self._raw, self._unreadable = {}, {}, []
        self.partial = False
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, list):
                raise ValueError(f"expected a list, not {type(data).__name__}")
        except (OSError, ValueError, RecursionError) as exc:
            self._set_aside(exc)
            return
        for d in data:
            rec = self._parse_entry(d)
            if rec is None:
                self._unreadable.append(d)
                continue
            rid = getattr(rec, self.id_field)
            cur = self.records.get(rid)
            if cur is None or int(rec.version) >= int(cur.version):
                self.records[rid] = rec
                self._raw[rid] = d
        if self._unreadable:
            log.warning("%s: %d unreadable entr%s in %s kept as-is (written back "
                        "unchanged)", self.name, len(self._unreadable),
                        "y" if len(self._unreadable) == 1 else "ies", self.path)
        log.info("%s: loaded %d record(s) from %s", self.name, len(self.records),
                 self.path)

    def _set_aside(self, err: Exception) -> None:
        """The document is unreadable: move it to ``<path>.corrupt-<stamp>`` and
        start empty with persistence on. If it cannot be moved, mark the load
        partial so no flush ever overwrites it."""
        path = str(self.path)
        aside = DurableJson.aside_path(path, "corrupt")
        try:
            os.replace(path, aside)
        except OSError as exc:
            self.partial = True
            log.error("%s: could not read %s (%s) and could not move it aside (%s) — "
                      "the table starts empty and will NOT be written this run, so "
                      "the file is kept as it is; fix or move it and restart",
                      self.name, path, err, exc)
            return
        log.error("%s: could not read %s (%s) — moved it aside to %s; the table "
                  "starts empty and is written again (clients re-publish their "
                  "records on their next connect)", self.name, path, err, aside)

    def _parse_entry(self, d: Any) -> Any:
        if not isinstance(d, dict):
            return None
        try:
            rec = json_format.ParseDict(d, self.pb_type(), ignore_unknown_fields=True)
        except (json_format.ParseError, TypeError, ValueError, RecursionError):
            return None
        return rec if getattr(rec, self.id_field) else None

    def mark_dirty(self) -> None:
        """Persist soon — coalesce a burst (e.g. a client's snapshot on connect)
        into one atomic write instead of O(N) rewrites of a growing file."""
        if not self.path or self._save_pending:
            return
        self._save_pending = True
        try:
            asyncio.get_running_loop().call_later(self._flush_delay, self.flush)
        except RuntimeError:                     # no loop (tests, shutdown) → write now
            self.flush()

    def flush(self) -> bool:
        """Write the table atomically (temp file + replace). Refused after a
        partial load. Returns True when the file was written."""
        self._save_pending = False
        if not self.path:
            return False
        if self.partial:
            if not self._refusal_logged:
                self._refusal_logged = True
                log.error("%s: NOT writing %s — it could not be read at startup and "
                          "would be overwritten with the subset in memory",
                          self.name, self.path)
            return False
        try:
            data = [self._raw[rid] if rid in self._raw else
                    json_format.MessageToDict(rec, preserving_proto_field_name=True)
                    for rid, rec in self.records.items()]
            data.extend(self._unreadable)
            tmp = self.path + ".tmp"
            folder = os.path.dirname(self.path) or "."
            os.makedirs(folder, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())            # the bytes are on disk before …
            os.replace(tmp, self.path)           # … the atomic rename points at them
            _fsync_dir(folder)                   # … and the rename itself is durable
        except Exception as exc:                 # noqa: BLE001 — a write path never raises
            log.warning("%s: could not persist to %s: %s", self.name, self.path, exc)
            return False
        return True

    # -- records -------------------------------------------------------------------
    def get(self, rid: str) -> Any:
        return self.records.get(rid)

    def snapshot(self) -> list:
        """Every stored record — live AND tombstones — so a reconnecting peer
        converges (it may need a delete it missed while away)."""
        return list(self.records.values())

    def publish(self, record: Any) -> "str | None":
        """Merge ``record`` (LWW, ``recordkind.accepts``). Returns the event type it
        was fanned out as (``"ADDED"``/``"UPDATED"``/``"REMOVED"``), or None when it
        was stale or an idempotent same-version re-send (nothing stored or sent)."""
        rid = getattr(record, self.id_field)
        cur = self.records.get(rid)
        if not accepts_record(cur, record):
            return None
        self.records[rid] = record
        self._raw.pop(rid, None)                 # the record changed: write it anew
        self.mark_dirty()
        etype = REMOVED if record.deleted else (ADDED if cur is None else UPDATED)
        self._emit(etype, record)
        return etype

    def delete(self, rid: str, version: int, origin_id: str = "",
               carry: tuple = (), *, copy_all: bool = False) -> "str | None":
        """Tombstone ``rid``. The tombstone's version must beat the live one to win
        LWW; it is bumped to the current version + 1 when the caller's is not higher.
        The scalar fields named in ``carry`` are copied from the current record (the
        audit context of the REMOVED event); ``copy_all`` copies the WHOLE current
        record instead, repeated and map fields included (a sample tombstone keeps
        its parents, or its descendants' lineage would be cut, §18.2)."""
        cur = self.records.get(rid)
        if cur is not None and version <= cur.version:
            version = cur.version + 1
        tomb = self.pb_type()
        if cur is not None and copy_all:
            tomb.CopyFrom(cur)
        elif cur is not None:
            for f in carry:
                setattr(tomb, f, getattr(cur, f))
        setattr(tomb, self.id_field, rid)
        tomb.version = version
        tomb.deleted = True
        tomb.origin_id = origin_id
        return self.publish(tomb)

    # -- watchers --------------------------------------------------------------------
    def add_watcher(self, q: "asyncio.Queue") -> None:
        self.watchers.add(q)

    def remove_watcher(self, q: "asyncio.Queue") -> None:
        self.watchers.discard(q)

    def _emit(self, etype: str, record: Any) -> None:
        event = (self._make_event(etype, record) if self._make_event is not None
                 else (etype, record))
        for q in self.watchers:
            offer_reliable(q, event)             # bounded; overflow → resync, never a drop
