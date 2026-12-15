"""Zarr-backed local store (DESIGN §7.4). See package docstring.

On-disk layout (a Zarr group tree)::

    <root>/
      devices/                       per-device provenance records (not a source)
      logs/                          RESERVED for a later release's store logs: never
                                     a source, skipped by sources() and every sweep
                                     (a rollback must not show a phantom "logs" source)
      <source-uuid>/                 group = one source (logical identity)
        .attrs: name, unit, dtype, epochs:[keys...], config:[[t,key,val]...]
        <epoch-key>/                 group = one config-epoch (homogeneous shape)
          .attrs: t0, t1, n, levels, config:{...}, nonmono (only when set),
                  origin (only when set: "hub" = data received from the hub)
          t   [>=n] f8               raw timestamps (epoch seconds, monotonic
                                     unless the epoch is flagged nonmono)
          v   [>=n] f8               raw values  (scalar; trace adds a trailing dim)
          r{L}_t / r{L}_min / r{L}_max   the min/max rollup pyramid, L = 1..levels

The epoch attr ``n`` is the single COMMIT POINT. An append creates the group and
arrays before listing the epoch name, grows and writes the arrays from the
committed ``n`` (never from the array shape), and commits ``n`` together with t1,
cidx, ... in ONE attrs write, last. A crash or a failed write in between leaves
rows past ``n`` that no reader sees (every read is bounded by ``n``) and the next
append overwrites, so retrying the same samples is idempotent. The arrays are
grown to the END of their tail chunk (``_capacity``), not to ``n``, so an array's
shape is a capacity, never a row count: the rows between ``n`` and the shape are
unwritten (or torn) and invisible, and the per-array metadata is rewritten once
per chunk instead of once per flush.

t0/t1 are the MIN/MAX of the committed times. Timestamps are expected to be
non-decreasing, but an epoch whose times go backwards (a clock step, a late
backfill, a legacy epoch) is never refused: append, finalize_rollups, coverage
and scan_nonmonotonic FLAG it with ``nonmono``, and every reader of a flagged
epoch ignores the chunk index and the pyramid and reads a full-epoch time mask,
sorted (correct, O(epoch) per read). Unflagged epochs are read by bisection.
The one exception is the hub side of sync: apply_chunk REFUSES a synced chunk
whose times go backwards (ChunkRejected), and the sync never uploads an epoch
flagged here, so a hub never stores a backward step.

An epoch holding data received FROM the hub (a pin, a viewer's persisted remote
readings) is stamped ``origin: "hub"`` with its first rows. It reads like any
other epoch, but syncable_epoch_lengths() (what the sync uploads from) leaves it
out, together with legacy pin epochs (a name starting "pin-") written before the
attr existed: hub data is never uploaded back to the hub.

Readers filter epochs on an in-memory per-source INDEX of the epoch attrs (n,
t0/t1, modality, levels, rolled_n, dirty, cidx, intervals, nonmono), loaded once
per source per process and kept current by every epoch attrs write (see
_epoch_index): a windowed read opens only the epochs that overlap its window, and
reads them in time order (t0), never in listing order.

Reads go through ``query`` (resolution-aware min/max envelope) and ``coverage``.
The config/state stream is sparse, so it lives in the source's attrs as
``[[t, key, value], ...]`` — folded to "state at T" by ``config_at``.
"""

from __future__ import annotations

import functools
import logging
import math
import os
from typing import cast
import re
import threading
from urllib.parse import quote

import numpy as np
import zarr

_F = 16              # rollup downsample factor between pyramid levels
_TOP = 512           # build levels until the top tier has <= this many buckets
# Raw array chunk (DESIGN §21 Tier-1). 16k samples ≈ 128 KB: a 2-s tail append
# rewrites ONE small chunk per array, not an 8 MB one (the old 1<<20 forced a
# growing read-modify-write every flush — audit mechanism #2). It still rewrites
# the tail chunk of t and of v whole, plus the epoch zarr.json, however few samples
# it adds; the t and v zarr.json are rewritten only when the tail crosses into a
# new chunk (arrays are grown to _capacity, not to n — M7 lever). bench.flush_cost
# measures what a flush costs.
# Chunk size is fixed at array creation, so this applies to new epochs; existing
# stores keep theirs.
_CHUNK = 1 << 14     # raw array chunk (~16k samples)


def _arr(node) -> "zarr.Array":
    """An epoch's array handle: ``group["t"]`` is typed Array | Group, the store only
    ever puts arrays there."""
    return cast(zarr.Array, node)


def _capacity(n: int, chunk: int) -> int:
    """The array length an epoch holding ``n`` committed rows is grown to: the end
    of its tail chunk (at least one chunk). Growing per chunk instead of per append
    turns the two array-metadata rewrites (one zarr.json per array per flush, ~20 %
    of a flush — M7) into one pair per chunk. Rows between n and the capacity are
    never read: every reader is bounded by the committed n (module docstring)."""
    return max(1, -(-int(n) // int(chunk))) * int(chunk)
# Trace epoch time-array chunk (scans per t chunk): sizes the trace 't' array, the
# per-chunk time index ('cidx') and the windowed trace read — all three must agree.
_TCHUNK = 4096
# finalize_rollups reads the raw chunks wholly below the committed n with the store
# lock RELEASED (only the partial tail chunk under it). Revert switch: False reads
# the whole snapshot under the lock again.
_FINALIZE_UNLOCKED_READ = True

# Gap/coverage algebra + display decimation live in the shared policy modules
# (DESIGN §22 I-10) — one implementation for the store, RAM tier, and resolver.
from .decimate import downsample as _downsample
from .decimate import interleave as _interleave
from .intervals import GAP_K as _GAP_K
from .intervals import gap_threshold as _gap_threshold
from .intervals import split_intervals as _split_intervals
from .intervals import split_raw as _split_raw
from .intervals import widen as _widen
from . import retention

log = logging.getLogger(__name__)

# The epoch attrs a reader decides on, mirrored in memory per source (see
# ZarrStore._epoch_index). A key absent from the attrs is absent from the mirror,
# so meta.get(k, default) answers exactly as attrs.get(k, default) would.
_EPOCH_META = ("n", "t0", "t1", "modality", "levels", "rolled_n", "dirty", "cidx",
               "intervals", "nonmono")


# A synced epoch name becomes a group (a directory) under its source: one path
# segment, never '..' or the group's own metadata document (see apply_chunk).
_EPOCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")


class ChunkRejected(ValueError):
    """apply_chunk refused a synced chunk: a bad source or epoch name, a
    non-finite time or value, times that go backwards, or a malformed shape.
    Nothing was written."""


class OffsetMismatch(ChunkRejected):
    """apply_chunk refused a synced chunk whose start offset is not the epoch's
    committed n: the sender's view of the epoch is stale (another pass got there
    first). Nothing was written; ``have`` is the n the epoch holds."""

    def __init__(self, have, start):
        self.have, self.start = have, start
        super().__init__(f"offset mismatch: chunk starts at {start}, epoch holds {have}")


class _EpochReads:
    """Array handles on ONE epoch for ONE read call (see ZarrStore._read_handles):
    ``eg[name]`` serves the writer's cached handle when given one, else opens the
    array straight by its store path on first use (one metadata read, no group
    opened) and keeps it for the rest of this call only. Never cached on the
    store: a reader-side handle cache would grow with every epoch ever read."""

    __slots__ = ("_root", "_path", "_arrays")

    def __init__(self, root, path: str, arrays: dict):
        self._root, self._path, self._arrays = root, path, arrays

    def __getitem__(self, name):
        a = self._arrays.get(name)
        if a is None:
            a = self._arrays[name] = self._root[f"{self._path}/{name}"]
        return a


def _locked(fn):
    """Serialize a public method behind the store's RLock (DESIGN §21.2): one
    writer (the store-writer pump) + many readers (resolver, sync, export, GUI
    shutdown) share this object, and zarr does not promise read-during-resize
    safety on one open group. RLock because publics call publics. Rule for new
    code: public methods take the lock; ``_``-helpers assume it is held."""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        with self._lock:
            return fn(self, *a, **k)
    return wrapper


class ZarrStore:
    _DEVICES = "devices"        # top-level group holding per-device provenance records
    _LOGS = "logs"              # reserved top-level group (a later release's store logs)
    _NOT_SOURCES = frozenset((_DEVICES, _LOGS))   # top-level groups that are no source

    # On-disk format version. Stamped on the store root + every source/device/epoch group
    # so a future breaking layout change has a home and a way to tell old bytes from new
    # (you cannot retrofit a version onto data already written — audit 2026-07-05). Readers
    # branch on `schema_version()`; add entries to MIGRATORS when the layout changes.
    SCHEMA_VERSION = 1
    MIGRATORS: dict = {}        # {from_version: callable(root) -> None}, run in order

    def __init__(self, root, mode: str = "a"):
        self.root = zarr.open_group(store=str(root), mode=mode)
        self._lock = threading.RLock()   # see _locked — cross-thread store access
        self._key_cache: dict = {}       # group name -> source key (immutable mapping)
        self._cov_cache: dict = {}       # uuid -> {"out": [...], "per": {ep: ivs},
        #   "stale": set(ep)} — per-EPOCH coverage memo. An append marks only ITS epoch
        #   stale (it used to nuke the whole memo, so every 2 s flush forced a full
        #   re-read of every epoch on the next play tick / prefetch pass — store-lock
        #   hammering, GUI freezes §21.2); coverage() re-splits just the stale epochs,
        #   and a stale DIRTY epoch only its new tail (see _ivtail).
        self._ivtail: dict = {}          # (gname, epoch) -> [n_done, raw, thresh,
        #   n_base]: the incremental split of a dirty epoch's committed rows [:n_done]
        #   (raw = UNWIDENED [s, e] pairs) against the gap threshold estimated from
        #   its first n_base rows (see _tail_intervals). Re-splitting the whole live
        #   epoch after every append cost 188 ms per call on a 4M-sample epoch, under
        #   the store lock, with callers every 2 s per charted key.
        self._epoch_n: dict | None = None   # {(key, epoch): n} — maintained on append;
        #   epoch_lengths() used to sweep EVERY source × epoch group ever created under
        #   the lock (thousands of metadata reads on a lived-in store), and the sync
        #   thread calls it every 5 s — the 1:1-correlated cause of the store-writer
        #   backlog. Lazily built once, then O(1).
        self._epoch_origin: dict = {}    # {(key, epoch): origin attr, "" when unset}
        #   for syncable_epoch_lengths: filled by the epoch_lengths sweep and after
        #   every commit (see _note_epoch_origin); an epoch's origin never changes.
        self._handles: dict = {}         # (gname, epoch) -> (eg, t_array, data_array)
        #   append reopened the source group, epoch group and both arrays every flush
        #   (~6 metadata reads, each a sync→async round-trip); the writer is the only
        #   mutator, so cached handles stay coherent. Readers reuse them under the
        #   lock (see _read_handles) and open any other epoch fresh, uncached. A
        #   handle is cached only after a successful commit and dropped when a commit
        #   fails (see _write_epoch_attrs), so its attrs always hold the committed n.
        self._dtype_cache: dict = {}     # source key -> dtype (immutable; lock-free
        #                                  serve — see source_dtype)
        self._cidx: dict = {}            # (gname, epoch) -> [first t of each chunk] —
        #   the writer-side mirror of the epoch's COMMITTED "cidx" attr (see append;
        #   replaced only after a commit, and dropped with the handle when a commit
        #   fails, so the next append reloads it from the on-disk attrs together
        #   with n — see _write_epoch_attrs): lets a windowed read bisect to the 1-2
        #   chunks it needs instead of decompressing the WHOLE t array (O(epoch) per
        #   read; the play tick reads per 50 ms).
        self._emeta: dict = {}           # gname -> {epoch: meta} — the epoch attrs
        #   readers filter on (_EPOCH_META), per source in listed order: loaded once
        #   per source (_epoch_index), then maintained by _write_epoch_attrs, so a
        #   windowed read opens only the epochs it overlaps (it used to open every
        #   epoch group ever listed to test its t0/t1: O(epochs) metadata reads
        #   per read, ~0.5 s per narrow query on a 300-epoch source).
        self._sgroups: dict = {}         # gname -> the source group handle (_source)
        self._nonmono_warned: set = set()   # (gname, epoch) already warned about
        #   (one warning per epoch per process, also on a read-only store, where
        #   the flag cannot be written and detection repeats)
        # Stamp the version on a NEW (empty) store. An existing store with no stamp is
        # pre-versioning → reads back as 0 (legacy); we don't mislabel it as v1.
        if mode != "r" and "schema_version" not in self.root.attrs \
                and next(self.root.group_keys(), None) is None:
            self.root.attrs["schema_version"] = self.SCHEMA_VERSION

    def schema_version(self) -> int:
        """The store's on-disk format version (0 = written before versioning existed)."""
        return int(self.root.attrs.get("schema_version", 0))

    # -- sources -------------------------------------------------------------
    @staticmethod
    def _gname(key) -> str:
        # Zarr maps each group name to a directory, so the group name must be a
        # valid filename on EVERY platform. Source keys carry '/' (device/source)
        # and device ids like 'sim:gauge:A' carry ':' — and ':*?"<>|\\ are ILLEGAL
        # in Windows paths. Percent-encode every non-safe char into one flat,
        # reversible, cross-platform name (the original key is kept in attrs['key']).
        # `quote(safe="")` leaves only [A-Za-z0-9_.-~] and maps '/'→%2F, '%'→%25
        # exactly as the old scheme did, so colon-free keys keep the same group.
        return quote(str(key), safe="")

    @_locked
    def add_source(self, uuid, name="", unit="", dtype="scalar"):
        """Declare a source; only the first call for a key writes its attrs (a
        later call is a no-op: see set_source_meta to refresh name and unit). The
        dtype tag is set here once and never changes."""
        g = self.root.require_group(self._gname(uuid))
        if "key" not in g.attrs:                     # init once, original key kept
            g.attrs["schema_version"] = self.SCHEMA_VERSION
            g.attrs["key"] = str(uuid)
            g.attrs["name"], g.attrs["unit"], g.attrs["dtype"] = name, unit, dtype
            g.attrs["epochs"] = []
            g.attrs["config"] = []
            self._dtype_cache[str(uuid)] = dtype     # immutable → lock-free serves
        return g

    @_locked
    def set_source_meta(self, uuid, name=None, unit=None) -> bool:
        """Refresh a stored source's display name and its CURRENT unit (None
        leaves a field as it is); returns True when it wrote. One attrs write,
        only when a value differs. The unit over time is not kept here: the
        StoreWriter change-logs it per device (field ``unit:<source id>``, see
        device_meta_history). The dtype is not changed. Raises KeyError for a
        source the store does not hold."""
        g = self._source(uuid)
        upd = {k: str(v) for k, v in (("name", name), ("unit", unit))
               if v is not None and g.attrs.get(k) != str(v)}
        if upd:
            g.update_attributes(upd)                 # a fresh handle: current attrs
        return bool(upd)

    def sources(self) -> list:
        """All source keys — deliberately LOCK-FREE. The Timeline's 500 ms tick
        calls this on the GUI thread, and taking the store RLock queued the GUI
        behind the writer/sync side's long holds (an O(epoch) rollup rebuild or
        a sync sweep holds it for hundreds of ms — watchdog stalls, 2026-07-09).
        Safe without the lock: group LISTING is directory metadata (none of the
        array-resize hazard the lock exists for), and the name → key attr is
        IMMUTABLE and read once per group ever (cached). A group racing its own
        creation just resolves on the next tick; a transient listing failure
        serves the last-known catalog."""
        try:
            names = list(self.root.group_keys())
        except Exception:                        # noqa: BLE001 — mid-write listing race
            return list(self._key_cache.values())
        out = []
        for n in names:
            if n in self._NOT_SOURCES:
                continue
            k = self._key_cache.get(n)
            if k is None:
                try:
                    k = self.root[n].attrs.get("key", n)
                except Exception:                # noqa: BLE001 — group mid-creation
                    continue                     # → picked up next tick
                self._key_cache[n] = k
            out.append(k)
        return out

    # -- retention: usage, free space, epoch spans, deletion (store/retention.py) ----
    @property
    def path(self) -> str:
        """The store's directory on disk ('' for a non-local backing store)."""
        root = getattr(self.root.store, "root", None)
        return str(root) if root is not None else ""

    def usage(self, uuid=None) -> int:
        """Bytes on disk for one source (``uuid``) or the whole store. A directory
        walk over many small chunk files: on demand only (the storage dialog)."""
        if not self.path:
            return 0
        if uuid is None:
            return retention.dir_bytes(self.path)
        return retention.dir_bytes(os.path.join(self.path, self._gname(uuid)))

    def free_bytes(self) -> int:
        """Free bytes on the disk holding the store (0 for a non-local store)."""
        return retention.free_bytes(self.path) if self.path else 0

    @_locked
    def epoch_spans(self, uuid) -> list:
        """Every committed epoch of ``uuid`` as a retention.EpochSpan (epoch, t0, t1,
        n, bytes on disk), in listed order; [] for a source the store does not hold.
        Served from the epoch index; the sizes are one directory walk per epoch."""
        try:
            idx = self._epoch_index(uuid)
        except KeyError:
            return []
        gdir = os.path.join(self.path, self._gname(uuid)) if self.path else ""
        out = []
        for ep, meta in idx.items():
            n = self._committed_n(meta)
            if n <= 0 or meta.get("t0") is None or meta.get("t1") is None:
                continue                         # listed but never committed
            size = retention.dir_bytes(os.path.join(gdir, ep)) if gdir else 0
            out.append(retention.EpochSpan(ep, float(meta["t0"]), float(meta["t1"]),
                                           int(n), size))
        return out

    @_locked
    def delete_epochs(self, uuid, epochs) -> int:
        """Delete the listed epochs of ``uuid`` from disk and from the source's epoch
        list; returns the bytes they held. WHAT may go is the caller's decision
        (retention.prunable: never a recorded span, never an epoch the writer is
        appending to); this only does it safely: under the lock every per-epoch
        cache (writer handle, chunk-index mirror, coverage memo, incremental tail,
        length, origin) is dropped first, the group is removed, and the 'epochs'
        attr is rewritten LAST, so a crash in between leaves at worst a dangling
        name, which every reader already skips. Unlisted names are ignored."""
        want = {str(e) for e in epochs}
        if not want:
            return 0
        try:
            g = self._source(uuid)
        except KeyError:
            return 0
        gname = self._gname(uuid)
        listed = [str(ep) for ep in cast(list, g.attrs.get("epochs", []))]
        gone = [ep for ep in listed if ep in want]
        if not gone:
            return 0
        gdir = os.path.join(self.path, gname) if self.path else ""
        freed = 0
        for ep in gone:
            if gdir:
                freed += retention.dir_bytes(os.path.join(gdir, ep))
            self._handles.pop((gname, ep), None)
            self._cidx.pop((gname, ep), None)
            self._ivtail.pop((gname, ep), None)
            if self._epoch_n is not None:
                self._epoch_n.pop((uuid, ep), None)
            self._epoch_origin.pop((uuid, ep), None)
            self._nonmono_warned.discard((gname, ep))
            try:
                del g[ep]  # pyright: ignore[reportIndexIssue] — zarr 3 Group has __delitem__
            except (KeyError, FileNotFoundError):
                pass                             # a dangling name: nothing on disk
        self._cov_cache.pop(uuid, None)
        idx = self._emeta.get(gname)
        if idx is not None:
            for ep in gone:
                idx.pop(ep, None)
        g.attrs["epochs"] = [ep for ep in listed if ep not in want]
        return freed

    def source_dtype(self, uuid) -> str:
        """The stored datatype tag of a source ("scalar" | "trace" | "bool" | …,
        see StoreWriter._declare) — lets the replay path pick read_raw vs
        read_raw_trace. "scalar" if unknown.

        MEMOISED and served WITHOUT the store lock once known (a source's dtype is
        immutable): the display path calls this on the GUI thread per redraw, and
        taking the RLock queued the GUI behind the read pool's long epoch reads —
        watchdog: 7.7 s waiting for a one-word answer. Unknown sources are not
        cached (they may be added later)."""
        dt = self._dtype_cache.get(str(uuid))
        if dt is not None:
            return dt
        with self._lock:
            try:
                dt = self._source(uuid).attrs.get("dtype", "scalar")
            except KeyError:
                return "scalar"                      # not stored yet → don't cache
        self._dtype_cache[str(uuid)] = dt
        return dt

    @_locked
    def source_meta(self, uuid):
        """(name, unit, dtype) for a recorded source — so the dashboard can show
        historic channels as routable ports even with no live device. The unit is
        the latest one persisted; the unit a given sample was taken in comes from
        the device change-log (see set_source_meta)."""
        try:
            a = self._source(uuid).attrs
            return a.get("name", ""), a.get("unit", ""), a.get("dtype", "scalar")
        except KeyError:
            return "", "", "scalar"

    # -- devices (provenance: identity + metadata change-log, folds to record-at-T)
    # A per-device record stored ALONGSIDE the data so historic measurements carry
    # full provenance (which instrument, what calibration). Keyed by the source-key
    # prefix (uuid|instance_id). `current` is the latest merged snapshot; `meta` is
    # the change-log [[t, field, value], ...] — the emit_config/config_at pattern at
    # device granularity, so the record can be folded to "as of time T".
    def _device(self, device_id):
        return self.root[self._DEVICES][self._gname(device_id)]

    @_locked
    def put_device(self, device_id, fields: dict) -> None:
        """Create/refresh a device's identity + current metadata snapshot."""
        g = self.root.require_group(self._DEVICES).require_group(self._gname(device_id))
        if "device_id" not in g.attrs:
            g.attrs["schema_version"] = self.SCHEMA_VERSION
            g.attrs["device_id"] = str(device_id)
            g.attrs["meta"] = []
        g.attrs["current"] = dict(fields or {})

    @_locked
    def device_current(self, device_id) -> dict:
        """A device's current snapshot as last written by put_device. Attrs are
        persisted as JSON, so once reopened a tuple value reads back as a list.
        {} for an unknown device."""
        try:
            return dict(self._device(device_id).attrs.get("current", {}))
        except KeyError:
            return {}

    @_locked
    def emit_device_meta(self, device_id, t: float, field: str, value) -> None:
        """Append a metadata change [t, field, value] to a device's change-log."""
        g = self._device(device_id)
        ev = list(g.attrs.get("meta", []))
        ev.append([float(t), str(field), value])
        g.attrs["meta"] = ev

    @_locked
    def device_record_at(self, device_id, t: float) -> dict:
        """The device's metadata as of time t: the change-log folded (events with
        et <= t win). Falls back to the current snapshot when the log is empty or t
        precedes it. {} for an unknown device (old stores degrade gracefully)."""
        try:
            g = self._device(device_id)
        except KeyError:
            return {}
        meta = g.attrs.get("meta", [])
        rec: dict = {}
        for et, k, v in sorted(meta, key=lambda e: e[0]):   # by TIME, not insertion
            if et <= t:
                rec[k] = v                                  # greatest et ≤ t wins
        return rec or dict(g.attrs.get("current", {}))

    @_locked
    def device_meta_history(self, device_id, field: str) -> list:
        """Every change-log value for ONE field, sorted by time: [(t, value), ...].
        The timeline the σ reconstruction segments a window on (a field's model epochs).
        Empty for an unknown device / field."""
        try:
            g = self._device(device_id)
        except KeyError:
            return []
        out = [(float(et), v) for et, k, v in g.attrs.get("meta", []) if k == field]
        out.sort(key=lambda e: e[0])
        return out

    @_locked
    def device_records(self) -> list:
        """Current record of every known device — for /dev historic enumeration."""
        if self._DEVICES not in self.root:
            return []
        dg = self.root[self._DEVICES]
        return [dict(dg[n].attrs.get("current", {})) for n in dg.group_keys()]

    @_locked
    def device_ids(self) -> list:
        if self._DEVICES not in self.root:
            return []
        dg = self.root[self._DEVICES]
        return [dg[n].attrs.get("device_id", n) for n in dg.group_keys()]

    # -- store-and-forward sync (epoch-incremental copy, DESIGN §12.1) --------
    @_locked
    def epoch_lengths(self) -> dict:
        """{(source_key, epoch): n} — per-epoch sample counts. The hub reports
        these as the sync truth; the agent uploads any epoch tail the hub lacks.

        Served from an in-memory map maintained by append/append_traces. The old
        implementation swept every source × epoch group ever created (one zarr
        metadata read each) under the store lock — on a lived-in store that is
        thousands of reads, and the sync thread calls this every 5 s: the writer
        pump queued behind it, which was the metronomic store-writer backlog.
        The sweep now runs ONCE per process (first call), then it's a dict copy."""
        if self._epoch_n is None:
            out = {}
            for n in self.root.group_keys():
                if n in self._NOT_SOURCES:               # not a source group
                    continue
                g = self.root[n]
                key = g.attrs.get("key", n)
                for ep in g.attrs.get("epochs", []):
                    eg = self._open_epoch(g, ep)
                    if eg is not None:                   # a dangling name has no data
                        out[(key, ep)] = self._committed_n(eg.attrs)
                        self._epoch_origin.setdefault(
                            (key, ep), str(eg.attrs.get("origin", "") or ""))
            self._epoch_n = out
        return dict(self._epoch_n)

    @_locked
    def syncable_epoch_lengths(self) -> dict:
        """epoch_lengths() minus the epochs this store must never upload: those
        stamped ``origin: "hub"`` (data received from the hub: a pin, a viewer's
        persisted remote readings) and legacy pins (a name starting "pin-",
        written before the attr existed). Store-and-forward sync uploads from
        this; the hub's own sync state stays epoch_lengths(). The epochs stay
        local and readable like any other."""
        return {k: n for k, n in self.epoch_lengths().items()
                if self._epoch_origin.get(k, "") != "hub"
                and not k[1].startswith("pin-")}

    def _note_epoch_n(self, uuid, epoch: str, n: int) -> None:
        """Keep the epoch_lengths map current on write (call with the lock held)."""
        if self._epoch_n is not None:
            self._epoch_n[(str(uuid), epoch)] = int(n)

    def _note_epoch_origin(self, uuid, epoch: str, attrs) -> None:
        """After a successful commit: remember the epoch's origin from its
        committed ``attrs`` ("" when unset) for syncable_epoch_lengths. The attr
        rides the epoch's first commit and never changes, so the first note
        stands (call with the lock held)."""
        k = (str(uuid), epoch)
        if k not in self._epoch_origin:
            self._epoch_origin[k] = str(attrs.get("origin", "") or "")

    @_locked
    def read_epoch(self, uuid, epoch, start, end) -> dict:
        """Raw samples [start:end] of one epoch BY INDEX — the unsynced tail to
        upload. Self-describing so the hub can apply it verbatim. ``end`` is
        clamped to the committed n: rows past it are uncommitted."""
        eg = self._source(uuid)[epoch]
        a = eg.attrs
        end = min(int(end), self._committed_n(a))
        if a.get("modality") == "trace":
            return {"dtype": "trace", "t": np.asarray(eg["t"][start:end]),
                    "y": np.asarray(eg["y"][start:end]), "x": np.asarray(eg["x"][:])}
        return {"dtype": "scalar", "t": np.asarray(eg["t"][start:end]),
                "v": np.asarray(eg["v"][start:end])}

    @_locked
    def apply_chunk(self, uuid, epoch, chunk, expect_start=None) -> int:
        """Append a synced chunk (from read_epoch) at the same source/epoch — the
        hub side of store-and-forward — and return the epoch's new n.

        ``expect_start`` is the row offset the sender read the chunk from. When
        given, the chunk is appended only if it equals the epoch's committed n,
        else OffsetMismatch: two overlapping sync passes cannot append the same
        tail twice. The check and the append run under one lock hold.

        Everything is validated BEFORE anything is created, and a refused chunk
        raises ChunkRejected having written nothing: an empty source key; an
        epoch name that is not one safe path segment (_EPOCH_RE, no '..', not
        'zarr.json'); a non-finite time; times that go backwards inside the
        chunk; a first time below the epoch's last committed time (t1), or, on
        the legacy path with no offset (an old client), not strictly above it,
        so a blind replay of a held range always fails; scalar values that are
        non-finite or not one per time; trace scans whose ``y`` is not (k, m)
        with ``len(x) == m`` and m the width the epoch already holds. A chunk
        whose times go backwards is thus REFUSED here, never flagged (unlike
        append): the sync reports that epoch, skips it and syncs the next."""
        if not str(uuid):
            raise ChunkRejected("empty source key")
        if (not isinstance(epoch, str) or not _EPOCH_RE.fullmatch(epoch)
                or ".." in epoch or epoch == "zarr.json"):
            raise ChunkRejected(f"bad epoch name {epoch!r}")
        cur_n, cur_t1, cur_m = self._epoch_tail(uuid, epoch)
        if expect_start is not None and int(expect_start) != cur_n:
            if cur_n:
                # epoch_lengths (the sender's sync state) lags the committed n
                # after a commit that reached disk and then raised; without this
                # every later pass would re-read that stale n and be refused.
                self._note_epoch_n(uuid, epoch, cur_n)
            raise OffsetMismatch(cur_n, int(expect_start))
        t = np.asarray(chunk["t"], dtype="f8").ravel()
        k = len(t)
        if not np.all(np.isfinite(t)):
            raise ChunkRejected("non-finite timestamp in the chunk")
        if k > 1 and np.any(np.diff(t) < 0):
            raise ChunkRejected("timestamps go backwards inside the chunk")
        if k and cur_n > 0 and cur_t1 is not None:
            if expect_start is not None and t[0] < cur_t1:
                raise ChunkRejected(f"chunk starts at t={t[0]!r}, before the "
                                    f"epoch's last time {cur_t1!r}")
            if expect_start is None and t[0] <= cur_t1:
                raise ChunkRejected(f"chunk without an offset starts at t={t[0]!r}, "
                                    f"not after the epoch's last time {cur_t1!r}")
        if chunk["dtype"] == "trace":
            y = np.asarray(chunk["y"], dtype="f8")
            x = np.asarray(chunk["x"], dtype="f8").ravel()
            if y.ndim != 2 or y.shape[0] != k or len(x) != y.shape[1]:
                raise ChunkRejected(f"trace chunk: {k} times, scans of shape "
                                    f"{y.shape} and an axis of {len(x)} bins")
            if cur_m not in (None, y.shape[1]):
                raise ChunkRejected(f"trace chunk of {y.shape[1]} bins for an epoch "
                                    f"of {cur_m}")
        else:
            v = np.asarray(chunk["v"], dtype="f8").ravel()
            if len(v) != k:
                raise ChunkRejected(f"scalar chunk: {k} times but {len(v)} values")
            if not np.all(np.isfinite(v)):
                raise ChunkRejected("non-finite value in the chunk")
        if chunk["dtype"] == "trace":
            self.add_source(uuid, dtype="trace")
            self.append_traces(uuid, chunk["t"], chunk["x"], chunk["y"], epoch=epoch)
        else:
            self.add_source(uuid)
            self.append(uuid, chunk["t"], chunk["v"], epoch=epoch)
        try:
            return int(self._source(uuid)[epoch].attrs.get("n", 0))
        except KeyError:
            return 0

    def _source(self, uuid):
        """The source's group handle, cached per group name: opening it cost one
        metadata round trip per append (~7 % of a flush — M7). Coherent because
        every attrs write to a source group goes through this handle (this object
        is the store's only mutator in the process, the same assumption as
        _handles / _emeta); readers that open groups afresh see the disk, which
        every attrs write reaches at once. KeyError for a source the store does
        not hold (not cached: it may be added later)."""
        gname = self._gname(uuid)
        g = self._sgroups.get(gname)
        if g is None:
            g = self.root[gname]
            self._sgroups[gname] = g
        return g

    def _epoch_tail(self, uuid, epoch):
        """(n, t1, m) of one epoch from its committed attrs (the writer's cached
        handle when it holds the epoch, else a fresh open): the committed n, the
        max committed time (None when unset) and a trace epoch's bin count (None
        for scalars). (0, None, None) when the store holds no such source or
        epoch. Call with the lock held."""
        h = self._handles.get((self._gname(uuid), epoch))
        try:
            a = h[0].attrs if h is not None else self._source(uuid)[epoch].attrs
        except KeyError:
            return 0, None, None
        t1, m = a.get("t1"), a.get("m")
        return (self._committed_n(a), None if t1 is None else float(t1),
                None if m is None else int(m))

    @_locked
    def epoch_nonmono(self, uuid, epoch) -> bool:
        """True when the epoch is flagged ``nonmono`` (its times go backwards; see
        append). The sync never uploads such an epoch. False for a source or
        epoch the store does not hold. Served from the epoch index."""
        try:
            return bool(self._epoch_index(uuid).get(epoch, {}).get("nonmono"))
        except KeyError:
            return False

    @_locked
    def epoch_rollup_state(self, uuid, epoch) -> dict | None:
        """``{n, rolled_n, dirty, modality}`` of one epoch, or None when the store
        holds no such source or epoch: the committed n, the rows the last
        finalize_rollups rolled up (None before the first), whether appends have
        outdated the rollups since (``dirty``; False for a trace epoch, which has
        none) and "scalar" or "trace". What a rollup scheduler decides on (the
        hub's RollupScheduler, per synced push). Served from the epoch index, so
        no group is opened once the source's index is loaded."""
        try:
            meta = self._epoch_index(uuid).get(epoch)
        except KeyError:
            return None
        if meta is None:
            return None
        rolled = meta.get("rolled_n")
        return {"n": self._committed_n(meta),
                "rolled_n": None if rolled is None else int(rolled),
                "dirty": bool(meta.get("dirty")),
                "modality": meta.get("modality") or "scalar"}

    # -- config / state stream (sparse; folds to state-at-T) -----------------
    @_locked
    def emit_config(self, uuid, t: float, key: str, value) -> None:
        g = self._source(uuid)
        ev = list(g.attrs.get("config", []))
        ev.append([float(t), str(key), value])
        g.attrs["config"] = ev

    @_locked
    def config_at(self, uuid, t: float) -> dict:
        state: dict = {}
        for et, k, v in self._source(uuid).attrs.get("config", []):
            if et <= t:
                state[k] = v
        return state

    @_locked
    def config_events(self, uuid, t0=None, t1=None) -> list:
        return [(et, k, v) for et, k, v in self._source(uuid).attrs.get("config", [])
                if (t0 is None or et >= t0) and (t1 is None or et <= t1)]

    # -- write samples (chunk-wise append into the current/declared epoch) ---
    def _mark_epoch_stale(self, uuid, epoch: str) -> None:
        """An epoch grew/changed → invalidate ONLY its slice of the coverage memo
        (call with the lock held). Everything else in the memo stays warm."""
        c = self._cov_cache.get(uuid)
        if c is not None:
            c["stale"].add(epoch)

    # -- the commit discipline (helpers; call with the lock held) -------------
    @staticmethod
    def _committed_n(attrs) -> int:
        """An epoch's committed sample count: its ``n`` attr, the single commit
        point. Array shapes can run past it after a torn or failed append."""
        return int(attrs.get("n", 0) or 0)

    @staticmethod
    def _open_epoch(g, key):
        """The epoch group ``key`` of source group ``g``, or None when the source
        lists a name with no group (a crash between the name write and the group
        creation, in the order stores used before the commit discipline)."""
        try:
            return g[key]
        except KeyError:
            return None

    def _write_epoch_attrs(self, uuid, key, upd, eg_hint=None):
        """Write epoch attrs ``upd`` in ONE metadata write and return the refreshed
        handle. EVERY epoch attr write goes through here: zarr's update_attributes
        merges into the handle's IN-MEMORY attrs and rewrites the whole doc, so it
        must use the writer's cached handle when one exists (a stale handle would
        silently drop keys the cached one wrote); otherwise ``eg_hint`` (a handle
        the caller opened under this lock) or a fresh open. On success the cached
        handle is refreshed and the written keys are merged into the source's epoch
        index (self._emeta) when it is loaded; an epoch the index does not list (a
        name listed by an earlier failed call, or before the index was loaded)
        drops the source's index instead, so the next read reloads it from disk in
        listed order. On failure the handle, the chunk-index mirror (self._cidx)
        and the source's index are DROPPED: zarr merged ``upd`` into the handle's
        in-memory attrs before the failed save, so it would claim an uncommitted
        n; and the save may have reached disk before raising, so the mirrors may
        lag the committed n. The next append reopens the epoch from disk and
        reloads n and cidx together from its attrs; the next read reloads the
        index."""
        hk = (self._gname(uuid), key)
        h = self._handles.get(hk)
        eg = h[0] if h is not None else (
            eg_hint if eg_hint is not None else self._source(uuid)[key])
        try:
            eg = eg.update_attributes(upd)
        except BaseException:
            self._handles.pop(hk, None)
            self._cidx.pop(hk, None)
            self._emeta.pop(hk[0], None)
            raise
        if h is not None:
            self._handles[hk] = (eg, h[1], h[2])
        idx = self._emeta.get(hk[0])
        if idx is not None:
            meta = idx.get(key)
            if meta is None:
                del self._emeta[hk[0]]
            else:
                meta.update((k, v) for k, v in upd.items() if k in _EPOCH_META)
        return eg

    def _index_listed(self, uuid, key) -> None:
        """An append just listed epoch ``key`` in its source's 'epochs' attr: give
        it an (empty, uncommitted) entry in the source's index when that is loaded,
        so the index keeps the listed order and its first commit fills it."""
        idx = self._emeta.get(self._gname(uuid))
        if idx is not None:
            idx.setdefault(key, {})

    def _epoch_index(self, uuid) -> dict:
        """{epoch: meta} of one source, in listed order: the _EPOCH_META attrs of
        every listed epoch that has a group (a dangling name is skipped). Loaded
        on first use by one pass over the listed epochs (the writer's cached
        handle, else one group open each), then served from memory and kept
        current by _write_epoch_attrs, the funnel of every epoch attrs write. The
        same staleness assumption as _epoch_n, _handles and _cidx: this object is
        the only mutator of the store in the process. Raises KeyError for a source
        the store does not hold (not cached: it may be added later). Call with
        the lock held."""
        gname = self._gname(uuid)
        idx = self._emeta.get(gname)
        if idx is None:
            g = self._source(uuid)
            idx = {}
            for key in g.attrs.get("epochs", []):
                h = self._handles.get((gname, key))
                eg = h[0] if h is not None else self._open_epoch(g, key)
                if eg is not None and key not in idx:
                    a = eg.attrs.asdict()
                    idx[key] = {k: a[k] for k in _EPOCH_META if k in a}
            self._emeta[gname] = idx
        return idx

    def _overlapping(self, uuid, t0, t1, scalar: bool = True) -> list:
        """[(epoch, meta)] of the source's epochs with committed rows of the
        wanted modality (scalar, or trace when ``scalar`` is False) whose
        [meta t0, meta t1] overlaps [t0, t1], sorted by meta t0 (stable: ties
        keep the listed order). No group is opened once the index is loaded. []
        for a source the store does not hold."""
        try:
            idx = self._epoch_index(uuid)
        except KeyError:                             # source not in this store yet
            return []
        hits = [(k, m) for k, m in idx.items()
                if self._committed_n(m) and (m.get("modality") != "trace") == scalar
                and m["t1"] >= t0 and m["t0"] <= t1]
        hits.sort(key=lambda km: km[1]["t0"])
        return hits

    def _read_handles(self, uuid, key) -> _EpochReads:
        """Read access to one epoch's arrays for one read call: the writer's
        cached t and data handles when it holds the epoch (the live epoch, which
        the play tick reads every 50 ms; safe under the lock, which every append
        holds while it resizes them), every other array opened fresh by path on
        first use. Nothing is cached past the call. Callers bound every read by
        the committed n of the epoch's index entry, never by an array's shape.
        Call with the lock held."""
        gname = self._gname(uuid)
        h = self._handles.get((gname, key))
        arrays = {} if h is None else {"t": h[1], str(h[2].path).rsplit("/", 1)[-1]: h[2]}
        return _EpochReads(self.root, f"{gname}/{key}", arrays)

    def _repair_uncommitted(self, uuid, key, n0, arrays) -> int:
        """First open of an epoch in this process: return the base the next write
        starts at, cutting the arrays back to the committed n0 when their shapes
        disagree with it. A shape between n0 and the end of n0's tail chunk is the
        capacity an append grows to (_capacity) — or a tear inside that chunk — and
        is left alone: no reader sees those rows and the next write overwrites
        them. A shape BEYOND the tail chunk is a torn or failed append that crossed
        into new chunks; it is cut back (one warning). An array SHORTER than n0
        should be impossible (n is committed last); the base then drops to the rows
        really on disk."""
        shapes = [a.shape[0] for a in arrays]
        caps = [_capacity(n0, a.chunks[0]) for a in arrays]
        if all(n0 <= sh <= cap for sh, cap in zip(shapes, caps, strict=True)):
            return n0                        # committed rows + capacity to the chunk end
        if min(shapes) < n0:
            log.error("store: epoch %s/%s commits n=%d but holds only %s rows; "
                      "continuing from %d", uuid, key, n0, shapes, min(shapes))
            n0 = min(shapes)
        else:
            log.warning("store: epoch %s/%s: discarding %d uncommitted row(s) past "
                        "n=%d beyond its tail chunk (a torn or failed append)", uuid,
                        key, max(shapes) - n0, n0)
        for a in arrays:
            a.resize((n0,) + tuple(a.shape[1:]))
        return n0

    def _warn_nonmono(self, uuid, key, where: str) -> None:
        """Log ONE warning per epoch per process that its times go backwards."""
        wk = (self._gname(uuid), key)
        if wk not in self._nonmono_warned:
            self._nonmono_warned.add(wk)
            log.warning("store: epoch %s/%s has timestamps that go backwards (found by "
                        "%s); flagged nonmono, its reads sort a full-epoch mask",
                        uuid, key, where)

    @staticmethod
    def _span(a, tmin, tmax) -> dict:
        """t0/t1 widened to cover [tmin, tmax]: the epoch attrs ``a`` (where
        set) combined with the new bounds as min/max."""
        t0c, t1c = a.get("t0"), a.get("t1")
        return {"t0": tmin if t0c is None else min(float(t0c), tmin),
                "t1": tmax if t1c is None else max(float(t1c), tmax)}

    def _span_attrs(self, uuid, key, a, n0, t) -> dict:
        """The t0/t1 (as MIN/MAX) to commit with the batch ``t`` appended at the
        committed n0 of an epoch whose committed attrs are ``a``, plus
        ``nonmono: True`` when the batch goes backwards (inside itself, or below
        the committed t1) on an epoch not flagged yet. Never raises on order."""
        tmin, tmax = float(t.min()), float(t.max())
        bad = len(t) > 1 and bool(np.any(np.diff(t) < 0))
        if n0 > 0:
            t1c = a.get("t1")
            bad = bad or (t1c is not None and tmin < float(t1c))
            upd = self._span(a, tmin, tmax)
        else:                                        # the committed t0/t1 (if any) are
            upd = {"t0": tmin, "t1": tmax}           # of rows no longer committed
        if bad and not a.get("nonmono"):
            upd["nonmono"] = True
            self._warn_nonmono(uuid, key, "append")
        return upd

    def _detect_nonmono(self, uuid, key, a, t, where: str) -> dict:
        """For an UNFLAGGED epoch whose committed times ``t`` were read in full:
        {} when they never go backwards, else the attrs that flag it (nonmono and
        t0/t1 as min/max, which a legacy epoch stamped from its first/last rows)."""
        if len(t) < 2 or not np.any(np.diff(t) < 0):
            return {}
        self._warn_nonmono(uuid, key, where)
        return {"nonmono": True, **self._span(a, float(t.min()), float(t.max()))}

    @staticmethod
    def _masked_rows(eg, n, data, t0, t1):
        """The rows of a FLAGGED (nonmono) epoch with t0 <= t <= t1, sorted by
        time (stable: equal stamps keep their row order), as (t, data rows). The
        whole committed t[:n] is read and masked (no bisection: the times are not
        sorted); ``data`` ('v' or 'y') is read ONCE over the span of the selected
        rows, then indexed."""
        t = np.asarray(eg["t"][:n])
        sel = np.flatnonzero((t >= t0) & (t <= t1))
        if sel.size == 0:
            arr = eg[data]
            return t[:0], np.empty((0,) + tuple(arr.shape[1:]), dtype=arr.dtype)
        order = np.argsort(t[sel], kind="stable")
        lo, hi = int(sel[0]), int(sel[-1]) + 1       # flatnonzero is ascending
        vals = np.asarray(eg[data][lo:hi])[sel - lo]
        return t[sel][order], vals[order]

    @_locked
    def append(self, uuid, t, v, epoch: str = None, origin: str = "") -> None:
        """Append scalar samples ``t``/``v`` to ``epoch`` (default: the source's
        last epoch, or "e0"). Raises ValueError when their lengths differ.

        ``origin`` ("hub" for data received from the hub, see
        syncable_epoch_lengths) is stamped on the epoch with its first rows; on
        an epoch that already holds rows it is ignored (the first one stands).

        Commit order (see the module docstring): group and arrays first, then the
        epoch name, then the rows written at [n0, n0+len) with n0 the COMMITTED n,
        then ONE attrs write committing n. Only after that commit succeeds are the
        cached handle, the chunk-index mirror and the epoch_lengths map updated, so
        a failure anywhere leaves the epoch exactly as committed and a retry of the
        same samples rewrites the same cells.

        Times that go backwards (inside the batch, or below the committed t1)
        are appended all the same and flag the epoch ``nonmono`` in that commit,
        with one warning; t0/t1 commit as the min/max. Never raises on order."""
        t = np.asarray(t, dtype="f8").ravel()
        v = np.asarray(v, dtype="f8").ravel()
        if len(t) != len(v):
            raise ValueError(f"append {uuid!r}: {len(t)} timestamps but {len(v)} values")
        if len(t) == 0:
            return
        g = self._source(uuid)
        epochs = list(g.attrs.get("epochs", []))
        key = epoch or (epochs[-1] if epochs else "e0")
        hk = (self._gname(uuid), key)
        h = self._handles.get(hk)
        if h is None:
            eg = g.require_group(key)
            ta = _arr(eg["t"]) if "t" in eg else eg.create_array(
                "t", shape=(0,), chunks=(_CHUNK,), dtype="f8")
            va = _arr(eg["v"]) if "v" in eg else eg.create_array(
                "v", shape=(0,), chunks=(_CHUNK,), dtype="f8")
        else:
            eg, ta, va = h
        if key not in epochs:                        # listed only once the group exists
            epochs.append(key)
            g.attrs["epochs"] = epochs
            self._index_listed(uuid, key)
        self._mark_epoch_stale(uuid, key)            # coverage: this epoch only
        n0 = self._committed_n(eg.attrs)
        if h is None:
            n0 = self._repair_uncommitted(uuid, key, n0, (ta, va))
        n = n0 + len(t)
        cap = _capacity(n, _CHUNK)
        if ta.shape[0] < cap:                        # once per chunk, not per flush
            ta.resize((cap,))
        ta[n0:n] = t
        if va.shape[0] < cap:
            va.resize((cap,))
        va[n0:n] = v
        # ONE metadata write for all epoch attrs (each attrs assignment rewrites the
        # whole epoch zarr.json — three separate rewrites per flush measured; t0/t1
        # come from the new data and the committed attrs, so chunk 0 is never
        # re-read, mech #2).
        upd = {"n": n, "dirty": True}
        upd.update(self._span_attrs(uuid, key, eg.attrs, n0, t))
        if n0 == 0:
            upd["schema_version"] = self.SCHEMA_VERSION
            if origin:
                upd["origin"] = str(origin)
        cidx = self._chunk_index(hk, eg, n0, _CHUNK)
        for b in range(-(-n0 // _CHUNK) * _CHUNK, n, _CHUNK):
            cidx.append(float(t[b - n0]))            # first timestamp of a new chunk
        if cidx != self._cidx[hk]:
            upd["cidx"] = cidx                       # rides the SAME single doc write
        eg = self._write_epoch_attrs(uuid, key, upd, eg_hint=eg)   # the commit
        self._handles[hk] = (eg, ta, va)
        self._cidx[hk] = cidx
        self._note_epoch_n(uuid, key, n)
        self._note_epoch_origin(uuid, key, eg.attrs)

    def _chunk_index(self, hk, eg, n0, block) -> list:
        """A NEW list: the epoch's per-chunk first-timestamp index for the
        ceil(n0/block) chunks its committed rows occupy, for the caller to extend.
        The committed index is loaded from the 'cidx' attr when the writer-side
        mirror is empty (the epoch's first append in this process, or after a
        failed commit dropped it), then served from the mirror (which only a
        successful commit replaces), so entries an uncommitted append computed
        never reach the next one. A longer index is cut to ceil(n0/block). A
        shorter one (missing on an epoch written before the index existed, or
        damaged) is REBUILT from the committed rows by one strided read of t,
        O(epoch) once per process: read as an empty list, it would put the new
        block starts at positions 0.. and windowed reads would skip rows. A cut
        or rebuilt list differs from the mirror (the committed attr), so the
        caller's commit writes it even when no new block starts. Call with the
        lock held."""
        cidx = self._cidx.get(hk)
        if cidx is None:
            cidx = self._cidx[hk] = list(eg.attrs.get("cidx", []))
        want = -(-n0 // block)
        if len(cidx) < want:                         # none (legacy) is routine;
            log.log(logging.WARNING if cidx else logging.INFO,   # too few is damage
                    "store: epoch %s/%s: chunk index has %d of %d entries; "
                    "rebuilding it from the committed rows", hk[0], hk[1],
                    len(cidx), want)
            return np.asarray(eg["t"][0:n0:block], dtype="f8").tolist()
        return cidx[:want]

    def finalize_rollups(self, uuid, epoch: str = None) -> None:
        """(Re)build the min/max pyramid for an epoch (call on flush/close).

        An O(epoch) rebuild from raw, run on the rollup worker (never the GUI, never
        the store-writer pump). The store lock is held only around the SNAPSHOT
        bookkeeping and the WRITE-BACK — the bulk raw read and the downsample run
        unlocked, so the writer pump and readers no longer queue for the whole
        rebuild (the old whole-method lock held for hundreds of ms→seconds as the
        session epoch grew was a main source of both the store-writer backlog and
        multi-second GUI stalls). Data appended between snapshot and write-back
        simply leaves the epoch dirty (honest flag), exactly as an append right after
        a finalize would. The snapshot is the COMMITTED rows [:n] only; a listed
        epoch with no group is skipped.

        The snapshot: under the lock, fresh read handles (never the writer's
        cached ones, which append resizes in place), the committed n and the
        partial tail chunk [nfull:n] (at most one chunk); then, unlocked, the full
        chunks [:nfull]. That is safe because those chunks are immutable: append
        writes only from the committed n upward, the repair only cuts rows above
        n, and the raw arrays have no sharding codec (a write would rewrite a whole
        shard), so no chunk wholly below n is ever rewritten or deleted. Arrays
        whose t/v chunking differs, sharded arrays, or _FINALIZE_UNLOCKED_READ =
        False take the whole snapshot under the lock. The write-back stays locked:
        unlocked tier writes would let a query see tiers of mismatched lengths.

        A snapshot whose times go backwards (or an epoch already flagged) gets no
        pyramid: the epoch is flagged ``nonmono`` with levels 0, intervals split
        from the SORTED times, rolled_n = the snapshot length and t0/t1 widened
        to the min/max (a legacy epoch stamped its first/last rows). Readers of
        a flagged epoch ignore levels, rolled_n and intervals and mask raw."""
        with self._lock:
            g = self._source(uuid)
            gap_k = float(g.attrs.get("gap_k", _GAP_K))
            keys = [epoch] if epoch else list(g.attrs.get("epochs", []))
        for key in keys:
            hk = (self._gname(uuid), key)
            with self._lock:                     # snapshot this epoch's raw
                eg = self._open_epoch(g, key)
                if eg is None or eg.attrs.get("modality") == "trace" or "v" not in eg:
                    continue                     # trace epoch (stores 'y', not 'v') → scalar
                #                                  rollups/gap-split don't apply; never KeyError
                h = self._handles.get(hk)        # the writer's handle holds the committed n
                ca = (h[0] if h is not None else eg).attrs
                n = self._committed_n(ca)
                flagged = bool(ca.get("nonmono"))
                ta_r, va_r = eg["t"], eg["v"]    # fresh read handles, not the writer's
                c = ta_r.chunks[0]
                if (_FINALIZE_UNLOCKED_READ and va_r.chunks[0] == c
                        and ta_r.shards is None and va_r.shards is None):
                    # full chunks below n (and below both shapes: a repair of an
                    # array shorter than n restarts the writes at its shape)
                    nfull = min(n, ta_r.shape[0], va_r.shape[0]) // c * c
                else:
                    nfull = 0                    # the whole snapshot under the lock
                t = np.asarray(ta_r[nfull:n]); v = np.asarray(va_r[nfull:n])
            if nfull:                            # immutable full chunks: read UNLOCKED
                t = np.concatenate([np.asarray(ta_r[:nfull]), t])
                v = np.concatenate([np.asarray(va_r[:nfull]), v])
            if len(t) == 0:
                continue
            nonmono = flagged or (len(t) > 1 and bool(np.any(np.diff(t) < 0)))
            lvl, tiers = 0, []                   # computed UNLOCKED — the O(epoch) part
            if nonmono:                          # times go backwards: no pyramid (its
                t = np.sort(t)                   # buckets assume sorted t); split sorted
            else:
                ct, cmn, cmx = t, v.copy(), v.copy()
                while len(cmn) > _TOP:
                    lvl += 1
                    ct, cmn, cmx = _downsample(ct, cmn, cmx, _F)
                    tiers += [(f"r{lvl}_t", ct), (f"r{lvl}_min", cmn), (f"r{lvl}_max", cmx)]
            # contiguous-recording intervals, computed here (already an O(epoch) pass)
            # and cached on the epoch so coverage() stays a cheap attr read
            ivs = [[s, e] for s, e in _split_intervals(t, gap_k)]
            with self._lock:                     # write-back
                for name, arr in tiers:
                    self._put(eg, name, arr)
                # Attribute writes go through _write_epoch_attrs (the writer's cached
                # handle when one exists: appends during the unlocked compute updated
                # t1/n via it). n_now is the COMMITTED n, never the array shape.
                h = self._handles.get(hk)
                cur = h[0] if h is not None else g[key]      # fresh open = current attrs
                n_now = self._committed_n(cur.attrs)
                upd = {
                    "levels": lvl,
                    "intervals": ivs,
                    "rolled_n": int(len(t)),     # pyramid watermark: raw samples rolled —
                    #                              _query_epoch tops up the dirty tail past
                    #                              it from raw (coverage() is dirty-aware;
                    #                              query() must be too)
                    "dirty": n_now != len(t),    # appends during the unlocked compute
                }                                # keep the epoch honestly dirty
                if nonmono:                      # t is sorted here: t[0]/t[-1] = min/max
                    upd.update({"nonmono": True,
                                **self._span(cur.attrs, float(t[0]), float(t[-1]))})
                    if not cur.attrs.get("nonmono"):
                        self._warn_nonmono(uuid, key, "finalize_rollups")
                self._write_epoch_attrs(uuid, key, upd, eg_hint=cur)
                self._mark_epoch_stale(uuid, key)    # intervals/dirty changed

    @_locked
    def dirty_epochs(self, exclude=()) -> list:
        """[(source_key, epoch)] of every scalar epoch that holds committed rows but
        whose rollups are stale (``dirty``): an epoch a crashed session never
        finalized, or a hub epoch synced since its last finalize. The one sweep for
        anything that heals rollups with finalize_rollups. ``exclude`` is an epoch
        name or a collection of names to leave out (e.g. a writer's live session
        epoch). Opens every source × epoch group under the store lock, so call it
        off the GUI thread. Listed names with no group are skipped."""
        skip = {exclude} if isinstance(exclude, str) else set(exclude or ())
        out = []
        for name in self.root.group_keys():
            if name in self._NOT_SOURCES:                # not a source group
                continue
            g = self.root[name]
            key = g.attrs.get("key", name)
            for ep in g.attrs.get("epochs", []):
                if ep in skip:
                    continue
                eg = self._open_epoch(g, ep)
                if eg is None:
                    continue
                a = eg.attrs
                if self._committed_n(a) and a.get("dirty") and a.get("modality") != "trace":
                    out.append((key, ep))
        return out

    def scan_nonmonotonic(self, progress=None) -> int:
        """Explicit maintenance scan (never run automatically): read the committed
        times of every unflagged epoch, scalar and trace, and flag each one whose
        times go backwards (``nonmono``, with t0/t1 widened to the min/max: an
        epoch written before the check existed stamped its first/last rows).
        Epochs written since are flagged on write; this finds legacy ones that no
        finalize or coverage re-split has reached. Returns the number of epochs
        it flagged. ``progress(done, total)`` is called after each epoch.

        O(store): every epoch's t is read once. The store lock is held per epoch
        (not across the scan), so call it off the GUI thread. The flag write
        raises what the attrs write raises (e.g. on a read-only store)."""
        with self._lock:
            todo = []
            for name in self.root.group_keys():
                if name in self._NOT_SOURCES:            # not a source group
                    continue
                g = self.root[name]
                key = g.attrs.get("key", name)
                todo += [(g, key, ep) for ep in g.attrs.get("epochs", [])]
        flagged = 0
        for i, (g, key, ep) in enumerate(todo):
            with self._lock:
                eg = self._open_epoch(g, ep)         # None: listed name, no group
                h = self._handles.get((self._gname(key), ep))
                a = (h[0] if h is not None else eg).attrs if eg is not None else {}
                n = self._committed_n(a)             # the writer's handle: committed n
                upd = {}
                if n > 1 and not a.get("nonmono"):
                    upd = self._detect_nonmono(key, ep, a, np.asarray(eg["t"][:n]),
                                               "scan_nonmonotonic")
                if upd:
                    self._write_epoch_attrs(key, ep, upd, eg_hint=eg)
                    self._mark_epoch_stale(key, ep)  # coverage re-splits it sorted
                    flagged += 1
            if progress is not None:
                progress(i + 1, len(todo))
        return flagged

    def _put(self, g, name, arr):
        if name in g:
            g[name].resize(arr.shape); g[name][:] = arr
        else:
            # Fixed chunk size — NOT len(arr): chunk size is frozen at creation, so
            # sizing it to the first write froze early-session pyramids into hundreds
            # of tiny chunks that every later rollup rewrote one file at a time
            # (measured 2.5× the whole-rollup cost on a poisoned epoch). A small
            # array in a 16k chunk is just one partial chunk file.
            g.create_array(name, shape=arr.shape, chunks=(_CHUNK,), dtype=arr.dtype)
            g[name][:] = arr

    # -- read (the resolver tier protocol) -----------------------------------
    @_locked
    def has(self, uuid) -> bool:
        """Does this store hold any data for the source? Cheap presence test (the
        committed n in the epoch index: no group opened once it is loaded, no sample
        read) for Resolver.knows — a stored-vs-derived filter."""
        try:
            idx = self._epoch_index(uuid)
        except KeyError:
            return False
        return any(self._committed_n(m) for m in idx.values())

    @_locked
    def coverage(self, uuid) -> list:
        """Contiguous-recording intervals per source (the tier protocol). One epoch
        can yield SEVERAL intervals when a device went offline mid-session without
        rolling an epoch (the split is cached in ``intervals`` at finalize). A legacy
        epoch (finalized before gap-splitting existed) is migrated once, on demand.

        MEMOISED per source AND per epoch: an append marks only its own epoch stale,
        so a refresh re-splits just the live epoch instead of re-reading every epoch
        of the source (the old whole-source invalidation forced exactly that on every
        2 s flush; this is called per play tick on the GUI thread and repeatedly by
        the prefetch worker — recomputing it every time hammered the store lock +
        zarr sync and froze play, §21.2), and of a dirty live epoch it reads only
        the rows appended since the last call (see _tail_intervals). Epochs come
        from the epoch index, in listed order (a listed name with no group has
        none); a clean epoch's cached intervals are served from the index without
        opening it."""
        c = self._cov_cache.get(uuid)
        if c is not None and not c["stale"]:
            return c["out"]
        try:
            idx = self._epoch_index(uuid)
            g = self._source(uuid)
        except KeyError:                             # source not in this store yet
            return []
        gap_k = float(g.attrs.get("gap_k", _GAP_K))
        per = c["per"] if c is not None else {}
        stale = c["stale"] if c is not None else None
        out: list = []
        for key, meta in idx.items():
            ivs = per.get(key)
            if ivs is None or (stale is not None and key in stale):
                ivs = self._epoch_intervals(uuid, key, meta, gap_k)
                per[key] = ivs
            out.extend(ivs)
        self._cov_cache[uuid] = {"out": out, "per": per, "stale": set()}
        return out

    def _epoch_intervals(self, uuid, key, a, gap_k) -> list:
        """One epoch's contiguous-recording intervals (lock held via coverage()),
        decided on its index entry ``a`` and split from the committed rows [:n]
        only. A clean epoch's cached intervals are served without opening it. A
        dirty epoch (a trace epoch is always dirty: it never sets the attr) is
        split incrementally, reading only its new rows (_tail_intervals). A
        flagged (nonmono) epoch is always split from its SORTED raw times
        (O(epoch), no cached intervals). A full re-split of an unflagged epoch
        that finds times going backwards splits them sorted and flags the epoch,
        best-effort: on a read-only store the write fails and the detection
        repeats on the next re-split."""
        n = self._committed_n(a)
        if not n:
            return []
        if a.get("nonmono"):
            self._ivtail.pop((self._gname(uuid), key), None)
            t = np.asarray(self._read_handles(uuid, key)["t"][:n])
            ivs = _split_intervals(np.sort(t), gap_k)
            return [(float(s), float(e)) for s, e in ivs]
        # `intervals` is cached at finalize_rollups, but further append()s (dirty=True)
        # since the last rollup are NOT in it — trusting a stale `intervals` would under-
        # report the epoch and make resolver.read_raw DROP those on-disk samples from
        # exports / the processor re-stream. So gate on `dirty` FIRST and split the live
        # epoch from its raw timestamps, incrementally: only the rows appended since the
        # last call are read (_tail_intervals). Splitting even while dirty (not just
        # returning t0..t1) matters because a farther tier's union (_merge) would
        # otherwise swallow a real gap in the recording tail — the live view would ramp
        # across it until the next rollup (C2).
        if a.get("dirty", True):
            return self._tail_intervals(uuid, key, a, n, gap_k)
        ivs = a.get("intervals")
        if ivs is None:                              # legacy finalized → migrate once
            t = np.asarray(self._read_handles(uuid, key)["t"][:n])
            upd = self._detect_nonmono(uuid, key, a, t, "coverage")
            if upd:
                t = np.sort(t)
            ivs = _split_intervals(t, gap_k)
            upd["intervals"] = [[s, e] for s, e in ivs]
            try:
                self._write_epoch_attrs(uuid, key, upd)
            except Exception:                        # read-only store → recompute next time
                pass
        return [(float(s), float(e)) for s, e in ivs]

    def _tail_intervals(self, uuid, key, a, n, gap_k) -> list:
        """The intervals of a DIRTY, unflagged epoch's committed rows [:n], split
        incrementally (lock held via coverage()). The state self._ivtail[(gname,
        key)] = [n_done, raw, thresh, n_base] holds the unwidened split of rows
        [:n_done] against ``thresh``, the gap threshold of rows [:n_base]. When n
        grew, only t[n_done-1:n] (the last covered sample plus the new rows) is
        read and split against the SAME thresh; its first pair is joined onto the
        last covered one, so a gap on the seam starts a new interval at the first
        new row. Committed rows never change (append writes from the committed n
        up), so the covered prefix stays valid.

        Re-baselines (the whole t[:n] read, the threshold re-estimated) when there
        is no state, when n shrank below n_done, when n reached 2 * n_base (an
        amortised O(1) read per row), when the baseline had under 3 rows (the
        small-array rule of split_intervals: no cut at all), or when the new rows
        go backwards (append flags that itself; this catches an unflagged legacy
        epoch, which the full read then flags). Cost per call: O(new rows).

        Exactness: while the median positive dt of the baseline rows and of all
        rows stays <= GAP_MIN_S / gap_k (3.75 s at the defaults) the threshold is
        GAP_MIN_S both frozen and re-estimated, so the result equals the full
        split_intervals of t[:n]. Otherwise the threshold is the estimate of the
        first n_base rows until the next re-baseline (a gap the full split would
        cut may be bridged, or the other way round); finalize_rollups' intervals,
        split over the whole epoch, take over once the epoch is clean."""
        hk = (self._gname(uuid), key)
        eg = self._read_handles(uuid, key)
        st = self._ivtail.get(hk)
        if st is not None and st[3] >= 3 and st[0] <= n < 2 * st[3]:
            n_done, raw, thresh, _n_base = st
            if n > n_done:
                tt = np.asarray(eg["t"][n_done - 1:n])   # the last covered row + the tail
                if not np.any(np.diff(tt) < 0):
                    tail = _split_raw(tt, thresh)
                    raw[-1][1] = tail[0][1]          # tail[0] starts at t[n_done-1]
                    raw.extend(tail[1:])
                    st[0] = n
                else:
                    st = None                        # goes backwards: re-baseline
            if st is not None:
                return [_widen(s, e) for s, e in raw]
        t = np.asarray(eg["t"][:n])                  # re-baseline
        upd = self._detect_nonmono(uuid, key, a, t, "coverage")
        if upd:                                      # flagged: coverage re-splits it
            self._ivtail.pop(hk, None)               # sorted from now on
            try:
                self._write_epoch_attrs(uuid, key, upd)
            except Exception:                        # read-only store → detect next time
                pass
            ivs = _split_intervals(np.sort(t), gap_k)
            return [(float(s), float(e)) for s, e in ivs]
        thresh = _gap_threshold(t, gap_k)
        raw = [[float(t[0]), float(t[-1])]] if n < 3 else _split_raw(t, thresh)
        self._ivtail[hk] = [n, raw, thresh, n]
        return [_widen(s, e) for s, e in raw]

    @_locked
    def read_raw(self, uuid, t0, t1, local_only: bool = False):
        """FULL-RESOLUTION raw samples in [t0,t1] across epochs — **no rollup,
        no downsampling** (the analysis path: downsampling would low-pass-filter
        the physics). Returns (t, v) in time order. The window bounds memory,
        except on a flagged (nonmono) epoch, whose whole t is read and masked.
        Only the scalar epochs whose t0..t1 overlaps the window are opened (see
        _overlapping). `local_only` is accepted for a uniform store interface (a
        raw store has no remote tier — it is always local); it is ignored here."""
        ts, vs = [], []
        for key, a in self._overlapping(uuid, t0, t1, scalar=True):
            eg = self._read_handles(uuid, key)
            if a.get("nonmono"):                     # times go backwards: sorted mask
                tt, vv = self._masked_rows(eg, self._committed_n(a), "v", t0, t1)
                if len(tt):
                    ts.append(tt)
                    vs.append(vv)
                continue
            # bisect the per-chunk time index to the 1-2 chunks the window touches —
            # reading the WHOLE t array was O(epoch) per read, and the play tick
            # reads a small window every 50 ms. Epochs without a valid index (none,
            # or a length that does not match n) full-read; see _window_slice.
            lo, hi = self._window_slice(a, _CHUNK, t0, t1)
            t = np.asarray(eg["t"][lo:hi])
            i0 = lo + int(np.searchsorted(t, t0, side="left"))
            i1 = lo + int(np.searchsorted(t, t1, side="right"))
            if i1 > i0:
                ts.append(t[i0 - lo:i1 - lo])
                vs.append(np.asarray(eg["v"][i0:i1]))
        if not ts:
            return np.array([]), np.array([])
        t = np.concatenate(ts)
        v = np.concatenate(vs)
        if len(ts) > 1:                              # epochs come by t0, but may overlap
            order = np.argsort(t, kind="stable")
            t, v = t[order], v[order]
        return t, v

    @_locked
    def count_raw(self, uuid, t0, t1) -> int:
        """How many samples read_raw(uuid, t0, t1) returns, without reading a
        value: the same epochs (_overlapping), the same rules per epoch. A flagged
        (nonmono) epoch counts its masked t[:n]; an indexed one reads at most two
        t chunks (see _count_rows). 0 for a source the store does not hold. The
        hub counts a window before it builds a ReadRaw response."""
        n = 0
        for key, a in self._overlapping(uuid, t0, t1, scalar=True):
            n += self._count_rows(self._read_handles(uuid, key), a, _CHUNK, t0, t1)
        return n

    def _count_rows(self, eg, a, chunk, t0, t1) -> int:
        """Rows of ONE epoch with t0 <= t <= t1, as its windowed read selects
        them. ``a`` is its index entry, ``chunk`` the t chunk its cidx indexes.
        Flagged (nonmono): the masked count over t[:n]. No valid cidx, or a window
        within two chunks: searchsorted on t[lo:hi] (see _window_slice).
        Otherwise only the head chunk (for the first row >= t0) and the tail
        chunk (for the last row <= t1) are read: every row between them is in
        the window. Call with the lock held."""
        n = self._committed_n(a)
        if a.get("nonmono"):
            t = np.asarray(eg["t"][:n])
            return int(np.count_nonzero((t >= t0) & (t <= t1)))
        lo, hi = self._window_slice(a, chunk, t0, t1)
        cidx = a.get("cidx")
        if not cidx or len(cidx) != -(-n // chunk) or hi - lo <= 2 * chunk:
            t = np.asarray(eg["t"][lo:hi])
            return max(0, int(np.searchsorted(t, t1, side="right"))
                       - int(np.searchsorted(t, t0, side="left")))
        i0 = lo + int(np.searchsorted(np.asarray(eg["t"][lo:lo + chunk]), t0,
                                      side="left"))
        tl = ((hi - 1) // chunk) * chunk
        i1 = tl + int(np.searchsorted(np.asarray(eg["t"][tl:hi]), t1, side="right"))
        return max(0, i1 - i0)

    @staticmethod
    def _window_slice(a, chunk, t0, t1):
        """[lo, hi) sample-index bounds of the chunks whose time range can overlap
        [t0, t1], from the epoch's per-chunk first-timestamp index ('cidx' in its
        index entry ``a``, the mirror of the epoch attrs). lo starts the last chunk
        whose first stamp is BELOW t0 (not at or below it: a run of equal stamps
        can straddle a chunk start, and the rows equal to t0 at the end of the
        previous chunk are in the window); hi ends the last chunk starting at or
        below t1.
        Falls back to the committed rows [0, n), a correct but slower full read,
        when the index is missing (an epoch written before it existed) or its
        length is not ceil(n/chunk) (damaged or misaligned: bisecting it would
        silently skip rows). Only an append rebuilds the index, so this also
        protects readers of epochs no append touches again: a read-only opener,
        or a hub holding legacy epochs. A flagged (nonmono) epoch also gets
        [0, n): its chunk starts are not ordered, so no bisection is valid (its
        readers mask the whole epoch; see _masked_rows). hi never exceeds n."""
        n = int(a.get("n", 0))
        cidx = a.get("cidx")
        if not cidx or len(cidx) != -(-n // chunk) or a.get("nonmono"):
            return 0, n
        import bisect
        k0 = max(0, bisect.bisect_left(cidx, t0) - 1)    # last chunk starting < t0
        k1 = bisect.bisect_right(cidx, t1)               # chunks starting ≤ t1
        return k0 * chunk, min(n, k1 * chunk)

    # -- traces (2-D: a spectrum/scan per timestamp) -------------------------
    @_locked
    def append_trace(self, uuid, t, x, y, epoch: str, origin: str = "") -> None:
        """Append one scan (axis `x`, intensities `y`) at time `t`: append_traces
        with k=1 (see there for the axis/epoch/origin rules and the commit order)."""
        self.append_traces(uuid, [float(t)], x,
                           np.asarray(y, dtype="f8").reshape(1, -1), epoch=epoch,
                           origin=origin)

    @_locked
    def append_traces(self, uuid, t, x, Y, epoch: str, origin: str = "") -> None:
        """Append k scans sharing the axis `x`: times ``t[k]``, intensities
        ``Y[k, m]``, in ONE block write per array and ONE commit (a per-scan loop
        grew both arrays a row at a time and rewrote the attrs doc per scan, all
        under the store lock). Raises ValueError unless Y is 2-D with k rows. The
        axis is fixed within an epoch; the writer rolls to a new epoch on an axis
        change (config-epoch, DESIGN §7.4), so a width that differs from the
        epoch's is logged and the whole batch dropped. Same commit order as
        append: group and arrays first, then the epoch name, the rows written at
        the COMMITTED n, and one attrs write committing n last. Same order check
        as append too: scan times that go backwards (inside the batch, or below
        the committed t1) flag the epoch ``nonmono``; t0/t1 are the min/max.
        ``origin`` is stamped with the epoch's first scans, as in append."""
        g = self._source(uuid)
        t = np.asarray(t, dtype="f8").ravel()
        x = np.asarray(x, dtype="f8").ravel()
        Y = np.asarray(Y, dtype="f8")
        if Y.ndim != 2 or Y.shape[0] != len(t):
            raise ValueError(f"append_traces {uuid!r}: {len(t)} timestamps but "
                             f"scans of shape {Y.shape} (want ({len(t)}, m))")
        k, m = Y.shape
        if k == 0 or m == 0:
            return
        hk = (self._gname(uuid), epoch)
        h = self._handles.get(hk)
        if h is None:
            eg = g.require_group(epoch)
            ta = _arr(eg["t"]) if "t" in eg else eg.create_array(
                "t", shape=(0,), chunks=(_TCHUNK,), dtype="f8")
            ya = _arr(eg["y"]) if "y" in eg else eg.create_array(
                "y", shape=(0, m), chunks=(256, m), dtype="f8")
        else:
            eg, ta, ya = h
        if ya.shape[1] != m:                         # shape mismatch — should not happen
            log.warning("store: epoch %s/%s holds %d-bin scans; dropping %d scan(s) "
                        "of width %d", uuid, epoch, ya.shape[1], k, m)
            return
        epochs = list(g.attrs.get("epochs", []))
        if epoch not in epochs:                      # listed only once the group exists
            epochs.append(epoch)
            g.attrs["epochs"] = epochs
            self._index_listed(uuid, epoch)
        self._mark_epoch_stale(uuid, epoch)          # coverage: this epoch only
        n0 = self._committed_n(eg.attrs)
        if h is None:
            n0 = self._repair_uncommitted(uuid, epoch, n0, (ta, ya))
        if n0 == 0:                                  # the axis rides the first COMMITTED
            self._put(eg, "x", x)                    # scan (rewritten if one failed)
        n = n0 + k
        cap_t = _capacity(n, ta.chunks[0])
        if ta.shape[0] < cap_t:                      # once per chunk, not per scan batch
            ta.resize((cap_t,))
        ta[n0:n] = t
        cap_y = _capacity(n, ya.chunks[0])
        if ya.shape[0] < cap_y:
            ya.resize((cap_y, m))
        ya[n0:n] = Y
        # ONE metadata write per batch. t0/t1 come from the batch and the committed
        # attrs, so ta[0] is never re-read (no chunk-0 decompress — the scalar
        # path's mech-#2 fix).
        upd = {"n": n}
        upd.update(self._span_attrs(uuid, epoch, eg.attrs, n0, t))
        if n0 == 0:
            upd.update({"schema_version": self.SCHEMA_VERSION, "modality": "trace",
                        "m": int(m)})
            if origin:
                upd["origin"] = str(origin)
        cidx = self._chunk_index(hk, eg, n0, _TCHUNK)
        for b in range(-(-n0 // _TCHUNK) * _TCHUNK, n, _TCHUNK):
            cidx.append(float(t[b - n0]))            # first scan of each new t-chunk
        if cidx != self._cidx[hk]:
            upd["cidx"] = cidx
        eg = self._write_epoch_attrs(uuid, epoch, upd, eg_hint=eg)   # the commit
        self._handles[hk] = (eg, ta, ya)
        self._cidx[hk] = cidx
        self._note_epoch_n(uuid, epoch, n)
        self._note_epoch_origin(uuid, epoch, eg.attrs)

    @_locked
    def read_raw_trace(self, uuid, t0, t1, local_only: bool = False) -> list:
        """FULL-RES trace scans in [t0,t1] as per-epoch blocks (the axis differs
        per epoch): list of (times[k], Y[k, m], x[m]), one block per overlapping
        trace epoch in order of the epoch's t0, each block in time order (a
        flagged nonmono epoch is masked whole and sorted). For analysis/replay.
        `local_only` is accepted for a uniform store interface (ignored — a raw
        store is always local). read_raw_trace_blocks also names each block's
        epoch."""
        return [(t, Y, x) for _key, t, Y, x in self.read_raw_trace_blocks(uuid, t0, t1)]

    @_locked
    def read_raw_trace_blocks(self, uuid, t0, t1) -> list:
        """read_raw_trace with each block's epoch: list of (epoch, times[k],
        Y[k, m], x[m]). The hub sends the epoch with every block, so a client
        reading a window in pages can re-join one epoch's pages."""
        out = []
        for key, a in self._overlapping(uuid, t0, t1, scalar=False):
            eg = self._read_handles(uuid, key)
            if a.get("nonmono"):                     # times go backwards: sorted mask
                tt, yy = self._masked_rows(eg, self._committed_n(a), "y", t0, t1)
                if len(tt):
                    out.append((key, tt, yy, np.asarray(eg["x"][:])))
                continue
            lo, hi = self._window_slice(a, _TCHUNK, t0, t1)  # see read_raw: bisect the
            t = np.asarray(eg["t"][lo:hi])                 # per-chunk time index
            i0 = lo + int(np.searchsorted(t, t0, side="left"))
            i1 = lo + int(np.searchsorted(t, t1, side="right"))
            if i1 > i0:
                out.append((key, t[i0 - lo:i1 - lo], np.asarray(eg["y"][i0:i1]),
                            np.asarray(eg["x"][:])))
        return out

    @_locked
    def count_raw_trace(self, uuid, t0, t1) -> int:
        """How many intensities read_raw_trace(uuid, t0, t1) returns: the sum
        over its epochs of scans x bins, counted like count_raw (per _TCHUNK t
        chunk) without reading a scan. 0 for a source the store does not hold."""
        n = 0
        for key, a in self._overlapping(uuid, t0, t1, scalar=False):
            eg = self._read_handles(uuid, key)
            k = self._count_rows(eg, a, _TCHUNK, t0, t1)
            if k:
                y = eg["y"]
                n += k * (int(y.shape[1]) if len(y.shape) > 1 else 0)
        return n

    @_locked
    def query_trace(self, uuid, t0, t1, max_scans=400) -> list:
        """For the waterfall *display*: scans in the window, time-decimated to
        ~max_scans representative spectra (display only — never for math)."""
        out = []
        for (t, Y, x) in self.read_raw_trace(uuid, t0, t1):
            if len(t) > max_scans:
                idx = np.linspace(0, len(t) - 1, max_scans).astype(int)
                t, Y = t[idx], Y[idx]
            out.append((t, Y, x))
        return out

    @_locked
    def query(self, uuid, t0, t1, max_points=2000):
        """Windowed, resolution-aware min/max envelope, stitched across epochs.

        Picks the coarsest pyramid level that still yields >= the requested
        points in the window, so a wide query reads a tiny tier rather than raw.
        Returns (x, y) with NaN gaps between epochs. Only the scalar epochs whose
        t0..t1 overlaps the window are opened, and they are stitched in order of
        their t0, not their listing order: an epoch created later can hold older
        data (a pin), and listing order sent x backwards across it."""
        hits = self._overlapping(uuid, t0, t1, scalar=True)
        if not hits:
            return np.array([]), np.array([])
        # budget ∝ each epoch's overlap with the window (same rule as the resolver's
        # tier split) — an even per-epoch split let a handful of restart-stub epochs
        # steal a long epoch's resolution the moment they entered the window
        overlap = {k: max(0.0, min(t1, m["t1"]) - max(t0, m["t0"])) for k, m in hits}
        total = sum(overlap.values()) or 1.0
        xs, ys = [], []
        for key, m in hits:
            budget = max(50, int(max_points * overlap[key] / total))
            ex, ey = self._query_epoch(self._read_handles(uuid, key), m,
                                       max(t0, m["t0"]), min(t1, m["t1"]), budget)
            if len(ex):
                if xs:                       # break the polyline across epochs
                    xs.append([np.nan]); ys.append([np.nan])
                xs.append(ex); ys.append(ey)
        if not xs:
            return np.array([]), np.array([])
        return np.concatenate(xs), np.concatenate(ys)

    def _query_epoch(self, eg, meta, a, b, budget):
        """One epoch's [a, b] envelope within ~budget points. ``eg`` gives its
        arrays (see _read_handles); n, t0/t1, levels, dirty, rolled_n, cidx and
        nonmono come from its index entry ``meta``. A flagged (nonmono) epoch
        ignores levels and rolled_n: its sorted masked raw rows (see
        _masked_rows) go through the raw path's downsample/interleave."""
        n = int(meta["n"])
        span = max(1e-12, meta["t1"] - meta["t0"])
        wc = max(1.0, n * (b - a) / span)            # ~raw samples in the window
        nonmono = bool(meta.get("nonmono"))
        levels = int(meta.get("levels", 0))
        dirty = bool(meta.get("dirty", False))
        rolled = meta.get("rolled_n") if dirty else n
        factor = wc / budget
        # finest level that still fits the budget: buckets = wc / F^L <= budget
        # ⟺ L >= log_F(factor) ⟹ ceil; clamp to what the pyramid actually has.
        lvl = 0 if factor <= 1 or nonmono else \
            min(levels, math.ceil(math.log(factor) / math.log(_F)))

        def _slice(L):
            """The level-L min/max lanes over [a,b]. Raw (L=0) slices exactly; a
            pyramid level pads ONE bucket each side then clips its times into the
            window — bucket times are member MEANS, so a plain searchsorted clip
            shaved up to half a coarse bucket off each edge (the visible span
            shifted with every level switch)."""
            if L <= 0 and nonmono:
                t, v = self._masked_rows(eg, n, "v", a, b)
                return t, v, v
            if L <= 0:
                lo, hi = self._window_slice(meta, _CHUNK, a, b)   # cidx bisect —
                t = np.asarray(eg["t"][lo:hi])       # never the whole O(epoch) array
                j0 = lo + int(np.searchsorted(t, a, side="left"))
                j1 = lo + int(np.searchsorted(t, b, side="right"))
                v = np.asarray(eg["v"][j0:j1])
                return t[j0 - lo:j1 - lo], v, v
            rt = np.asarray(eg[f"r{L}_t"][:])
            j0, j1 = np.searchsorted(rt, [a, b])
            j0 = max(0, int(j0) - 1)
            j1 = min(len(rt), int(j1) + 1)
            return (np.clip(rt[j0:j1], a, b),
                    np.asarray(eg[f"r{L}_min"][j0:j1]),
                    np.asarray(eg[f"r{L}_max"][j0:j1]))

        if lvl <= 0 or (dirty and rolled is None):
            # raw: window small enough, a flagged epoch, or a legacy dirty epoch with
            # no pyramid watermark, where raw is the only correct answer (heals at
            # next finalize)
            tx, mn, mx = _slice(0)
            if len(tx) > budget * 2:                  # raw denser than asked → bucket
                txd, mn, mx = _downsample(tx, mn, mx, max(2, len(tx) // budget))
                return _interleave(txd, mn, mx)
            return tx, mn
        ct, cmn, cmx = _slice(lvl)
        # Smooth the F=16 level ladder: the "finest level that fits" can land as low
        # as budget/16 output buckets — a visible texture pop whenever a zoom crosses
        # a level threshold. If the chosen level is much coarser than the budget,
        # read one level finer (bounded: ≤ ~16×budget buckets) and fold it down to
        # ~budget (min/max of min/max composes) so density tracks budget smoothly.
        if len(ct) * 2 < budget and lvl >= 1:
            ct, cmn, cmx = _slice(lvl - 1)
        # whether the slice reached the window edges (the clip anchored it there) —
        # folding averages bucket times and would pull the endpoints back inside
        touch_a = len(ct) > 0 and ct[0] <= a + 1e-12
        touch_b = len(ct) > 0 and ct[-1] >= b - 1e-12
        if len(ct) > budget:
            ct, cmn, cmx = _downsample(ct, cmn, cmx, max(2, -(-len(ct) // budget)))
            if touch_a:
                ct[0] = a                            # re-anchor the window edges
            if touch_b:
                ct[-1] = b
        px, py = _interleave(ct, cmn, cmx)
        rolled = min(int(rolled), n)
        if dirty and rolled < n:
            # the pyramid ends at the last finalize; top up the appended-since tail
            # from raw (a chunk-bounded partial read, never past the committed n) —
            # otherwise a parked window ending "now" shows a right-edge hole that
            # vanishes on zoom-in, while coverage() (dirty-aware) still reports the
            # span as present
            tt = np.asarray(eg["t"][rolled:n])
            j0 = int(np.searchsorted(tt, a, side="left"))
            j1 = int(np.searchsorted(tt, b, side="right"))
            tx, vy = tt[j0:j1], np.asarray(eg["v"][rolled + j0:rolled + j1])
            if len(tx):
                if len(tx) > budget * 2:
                    txd, mn, mx = _downsample(tx, vy, vy, max(2, len(tx) // budget))
                    tx, vy = _interleave(txd, mn, mx)
                px = np.concatenate([px, tx]) if len(px) else tx
                py = np.concatenate([py, vy]) if len(py) else vy
        return px, py


