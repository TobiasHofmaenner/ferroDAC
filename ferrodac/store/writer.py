"""StoreWriter — always-on durable persistence of the live stream (DESIGN §7.4).

Subscribes to the engine (like the RAM HistoryBuffer does) and **continuously**
flushes every scalar reading and every complete trace scan into the durable
Zarr store, chunk-wise. This is the *ambient durable* tier: it grows as data
arrives so you can scroll back past the RAM ring, survive a restart, and
**retroactively record** a span you didn't hit Record on — the data is already
on disk. Recording stays a separate concern (it pins a span + materialises CSV
over the marked area); this just never loses the raw.

A failed reading is not data and is never persisted: a reading with status != 0
(even with a finite value), a non-finite scalar, or a trace scan with no finite
bin. Failed scans are dropped before the axis comparison, so a driver's fallback
axis on a failed sweep rolls no trace epoch. A scan with some NaN bins and
status 0 is data and is persisted as it is.

A store failure is isolated per source: the failing source's samples stay
pending (oldest first, tagged with their epoch) and are retried with
exponential backoff, while every other source keeps flushing. The retry is
exact because the store commits an epoch's ``n`` last (an append retried after
a failure rewrites the same cells). Pending data is bounded per source
(``max_pending`` samples, ``max_pending_scans`` scans; the oldest are dropped
and counted). Nothing a store failure raises reaches the bus pump: failures are
logged at a limited rate and counted in ``stats()``.

Each stored epoch keeps non-decreasing times (the store's fast reads rely on
it). A reading stamped strictly before the last one accepted for its key (a
wall-clock step back, or a remote agent's clock) rolls that key to a new epoch,
``<session epoch>-c<k>`` (traces: ``<that>__t<gen>``), and the source continues
there exactly as stamped; a closed scalar epoch gets its final rollup once its
last samples are flushed. Equal timestamps are legal and roll nothing. A key rolls at
most ``max_rolls`` times per process; after that, out-of-order readings are
dropped and counted (``ooo_dropped``). Rolls are counted in ``clock_steps`` and
logged, nothing else. A non-finite timestamp is not a sample: it is counted in
``errors`` (``feed``'s backstop) and never becomes a key's last accepted time.

A reading received from the hub (``origin == "hub"``: a viewer's remote reading)
is persisted too, for local scroll-back, but as its own stream: its session
epoch is ``<session epoch>__hub`` (rolls and trace epochs derive from that), the
store stamps it ``origin="hub"``, and the store-and-forward sync never uploads it
back to the hub. Its clock-step state (last time, rolls, the ``max_rolls``
budget) and trace-axis state are kept apart from the local readings of the
same key, so a late hub echo of a local device neither rolls nor joins the
local epoch.

A source is declared in the store at its first flush with the name, unit and
dtype its device declares (``set_source_meta``; a key with no declaration keeps
name = key, no unit and "scalar"/"trace"), and the stored name and unit follow
any later declaration. The unit over time is change-logged with the device's
provenance record (the field ``unit:<source id>``, pushed in
``set_device_records``), which the export reads to label every sample with the
unit it was taken in.

Grows indefinitely for now (retention config arrives with the search UI). Rollups
are rebuilt on a coarse cadence so query stays fast without paying O(N) per flush.
Qt-free.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque

import numpy as np

from ..core.errors import report
from ..core.reading import scalar_value
from ..core.trace import Trace
from . import retention

log = logging.getLogger(__name__)

_CHUNK = 4096            # samples buffered per source before a flush
_INTERVAL = 2.0         # …or once its oldest unflushed sample is this many seconds
#                         old, whichever first. The fd-store-flush thread enforces
#                         the age rule for quiet sources too, so while the store
#                         accepts writes a crash loses at most about this window
#                         (the durable store is the sole crash-safe write path)
_ROLLUP_EVERY = 50_000  # rebuild an epoch's rollup pyramid every N new samples
_DISK_CHECK_S = 2.0     # how often (writer clock) the free-space floor is checked
_MAX_PENDING = 500_000  # unflushed scalar samples kept per source (store failing)
_MAX_PENDING_SCANS = 256  # unflushed trace scans kept per source (store failing)
_BACKOFF_MAX = 30.0     # seconds: cap of the per-source retry backoff (1, 2, 4 … s)
_MAX_ROLLS = 32         # clock-step epoch rolls per key per process, then drop + count


def _norm(d) -> dict:
    """A device record in the form the store persists it: attrs are JSON, so a
    tuple is stored (and reads back after a restart) as a list. Records are
    compared in this form so a restart's stored snapshot matches the live one;
    default=str keeps a non-JSON value from raising here."""
    return json.loads(json.dumps(d, default=str))


class StoreWriter:
    def __init__(self, store, chunk=_CHUNK, flush_interval=_INTERVAL,
                 rollup_every=_ROLLUP_EVERY, *, clock=time.monotonic,
                 max_pending=_MAX_PENDING, max_pending_scans=_MAX_PENDING_SCANS,
                 max_rolls=_MAX_ROLLS, disk_floor_bytes=None):
        self.store = store
        # The free-space floor (store/retention.py): below it no append runs. A store
        # without a disk path (an in-memory fake) is never paused.
        self._floor = retention.FLOOR_BYTES if disk_floor_bytes is None else int(disk_floor_bytes)
        self._resume_at = self._floor + retention.RESUME_MARGIN_BYTES
        self._store_path = getattr(store, "path", "") or ""
        self._low_disk = False
        self._disk_free = None          # last free-bytes reading (None before the first)
        self._disk_next = float("-inf")  # writer-clock time of the next check
        self._live: set = set()         # (key, epoch) appended to in this process
        self._chunk = chunk
        self._interval = flush_interval
        self._rollup_every = rollup_every
        self._clock = clock             # monotonic seconds: flush age + retry backoff
        self._max_pending = max(1, int(max_pending))
        self._max_scans = max(1, int(max_pending_scans))
        self._max_rolls = max(0, int(max_rolls))
        # Pending (unflushed) data, per source key, oldest first. A scalar segment is
        # [epoch, deque(t), deque(v), origin]: a key's samples go to its last segment
        # while the epoch is unchanged, so a flush writes each segment to ITS epoch
        # (a hub-origin epoch's name differs from every local one, see _epoch_for).
        # A segment leaves the deque only once its append succeeded.
        self._pend: dict = {}           # key -> deque of [epoch, tb, vb, origin] segments
        self._tpend: dict = {}          # key -> deque of (epoch, t, x, y, origin) scans
        self._oldest: dict = {}         # key -> clock time of its oldest unflushed sample
        self._retry: dict = {}          # key -> (consecutive failures, next attempt time)
        self._dropping: set = set()     # keys in a cap-drop episode (logged once each)
        self._known: set = set()        # sources declared in the store
        self._written: set = set()      # (key, epoch) scalar epochs appended to
        self._since_rollup: dict = {}   # (key, epoch) -> samples appended since rollup
        # Per STREAM state, a stream being (key, hub): a key's local readings and the
        # ones received from the hub (origin "hub") are ordered and axis-tracked apart.
        self._trace_x: dict = {}        # stream -> last axis seen (for epoch rolling)
        self._trace_gen: dict = {}      # stream -> axis generation (epoch suffix)
        # Clock-step policy (_admit): a stream's epoch is _epoch_for(hub) until a
        # reading stamped before its last accepted one rolls it to
        # f"{_epoch_for(hub)}-c{k}".
        self._last_t: dict = {}         # stream -> t of its last accepted reading
        self._key_epoch: dict = {}      # stream -> its epoch once rolled
        self._rolls: dict = {}          # stream -> clock-step rolls so far (<= max_rolls)
        self._closing: set = set()      # (key, epoch) closed by a roll, still pending:
        #                                 rollup queued once its last segment lands
        self._ooo_keys: set = set()     # streams whose out-of-order drops were logged
        self._device_records: dict = {}  # device_id -> merged provenance snapshot (pushed
        #                                  from the GUI thread; captured at flush time)
        self._device_written: dict = {}  # device_id -> last snapshot persisted (_norm
        #                                  form, to diff); seeded from the store's
        #                                  current snapshot at the device's first flush
        self.device_log_writes = 0       # how often a changed record was logged. A reader
        #                                  that caches something from the change-log (the
        #                                  charts' σ models) reads it again when this moved
        self._source_meta: dict = {}     # source key -> declared {name, unit, dtype}
        #                                  (pushed from the GUI thread; see _declare)
        self._meta_written: dict = {}    # source key -> declaration last persisted
        # Counters for stats(). errors: failed store appends plus readings feed()
        # could not ingest; dropped: samples/scans discarded by the pending cap;
        # skipped_failed: failed readings not persisted (status != 0, or a trace
        # scan with no finite value); clock_steps: epoch rolls on a backward clock
        # step; ooo_dropped: out-of-order readings dropped once a key's rolls ran out.
        self.errors = 0
        self.dropped = 0
        self.skipped_failed = 0
        self.clock_steps = 0
        self.ooo_dropped = 0
        self.rollup_errors = 0          # failed finalize_rollups (rollup worker / stop)
        self._bad_readings = 0          # feed() ingest failures (rate-limits their log)
        # `feed` runs on the writer's own bus pump thread (DESIGN §21.2), but
        # `flush_all` is also a cross-thread entry point (Stop-Recording's export
        # task calls it while the pump is live), and so is the fd-store-flush
        # thread's `flush_due`. This lock guards the pending buffers and is held
        # across the store appends, so one key's segments are written in order by
        # exactly one thread at a time.
        self._buflock = threading.RLock()
        self._unsub = None
        self._flush_stop = threading.Event()
        self._flusher = None            # fd-store-flush: flush_due() on a timer
        # Rollup rebuilds are O(epoch) and grow all session — they must never run on
        # the pump thread (feed() can't drain during one → the store-writer backlog).
        # A dedicated worker drains this queue of (key, epoch); the pump only enqueues.
        self._rollup_due: list = []
        self._rollup_cv = threading.Condition()
        self._rollup_stop = False
        self._rollup_thread = None
        # One epoch per app launch, by decision (SI-12). Inside an epoch, coverage
        # is split at gaps longer than max(30 s, gap_k x the median cadence)
        # (intervals.split_intervals), so that rule alone breaks the line at a
        # long restart; a shorter restart is broken only by this epoch boundary.
        # The price: every per-epoch cost (listing, index load, sync bookkeeping)
        # grows with the number of launches. Continuing the previous launch's
        # clean scalar epoch is deferred: until rollups are incremental, each
        # rollup rebuild of a continued epoch would be O(source lifetime). A key
        # that rolls on a clock step continues in "<this>-c<k>" (_key_epoch).
        # Hub-origin readings get "<this>__hub" (_epoch_for).
        self._epoch = "s%d" % int(time.time())

    def _epoch_for(self, hub: bool) -> str:
        """The session epoch of a stream: self._epoch for local readings,
        "<self._epoch>__hub" for readings received from the hub (stamped
        origin "hub" in the store, never synced back)."""
        return self._epoch + ("__hub" if hub else "")

    # -- device provenance (snapshot pushed from the GUI thread) -------------
    def set_device_records(self, records: dict) -> None:
        """Latest merged provenance per device (id -> {fields}). Built on the GUI
        thread from descriptors + user metadata; persisted alongside the data at the
        source's next flush (under the writer's buffer lock, so store writes stay
        serialized). A single reference swap — safe to call concurrently with feed()."""
        self._device_records = {str(k): dict(v or {}) for k, v in (records or {}).items()}

    def _capture_device(self, key, t: float) -> None:
        """At a source's flush, persist/refresh its device's provenance record and
        append a change-log event for any field that changed. The first flush of a
        device in this process diffs against the snapshot the store already holds
        (an earlier launch's), so a restart logs only the fields that changed since;
        a device the store has never seen logs every field. An accuracy that a source
        still in the record no longer declares is logged as None, which every reader
        since 1.4.0 takes as "none from here on"; without that entry the old one would
        go on applying. Best-effort: a
        persistence hiccup must never break acquisition; it is reported
        (rate-limited, per device) and retried at the device's next flush. Skips
        non-device keys (virtual/derived/ui) — their prefix isn't a known device."""
        did = str(key).split("/", 1)[0]
        try:
            rec = self._device_records.get(did)
            if not rec:
                return
            rec_n = _norm(rec)
            prev = self._device_written.get(did)
            if prev is None:
                current = getattr(self.store, "device_current", None)
                prev = _norm(current(did)) if current is not None else {}
                self._device_written[did] = prev
            if prev == rec_n:
                return
            self.store.put_device(did, rec)
            first = not prev
            for f, v in rec_n.items():
                if first or prev.get(f) != v:
                    self.store.emit_device_meta(did, float(t), f, v)
            for f in prev:
                kind, _, channel = f.partition(":")
                if kind == "uncertainty" and f not in rec_n and f"unit:{channel}" in rec_n:
                    self.store.emit_device_meta(did, float(t), f, None)
            self._device_written[did] = rec_n
            self.device_log_writes += 1              # last: the log holds it all by now
        except Exception:                            # noqa: BLE001 — never block writes
            report(log, "device provenance capture", key=did)

    # -- lifecycle -----------------------------------------------------------
    def attach(self, engine) -> None:
        # The durable write path runs on its OWN bus pump thread (DESIGN §21.2):
        # lossless + per-source ordered, and a slow disk can never stall the GUI.
        if self._unsub is None:
            self._unsub = engine.subscribe(self.feed, thread="worker",
                                           mode="lossless", name="store-writer")
        if self._flusher is None:       # flushes quiet sources (no reading → no
            self._flush_stop.clear()    # flush from feed) once they are due
            self._flusher = threading.Thread(target=self._flush_loop,
                                             name="fd-store-flush", daemon=True)
            self._flusher.start()

    def stop(self) -> None:
        if self._unsub is not None:
            close = getattr(self._unsub, "close", None)
            if close is not None:
                close(timeout=10.0)     # deliver the backlog, then join the pump —
            else:                       # self-sufficient regardless of shutdown order
                self._unsub()
            self._unsub = None
        self._flush_stop.set()          # retire the periodic flusher
        if self._flusher is not None:
            self._flusher.join(timeout=10.0)
            self._flusher = None
        with self._rollup_cv:           # drain + retire the rollup worker
            self._rollup_stop = True
            self._rollup_cv.notify()
        if self._rollup_thread is not None:
            self._rollup_thread.join(timeout=10.0)
            self._rollup_thread = None
        failed = self.flush_all()       # caller thread; race-free (pump is joined,
        if failed:                      # ZarrStore serializes behind its RLock)
            log.error("store writer: %d source(s) could not be written at stop; "
                      "their unflushed data is lost: %s", len(failed), ", ".join(failed))
        for key, ep in sorted(self._written):
            self._rollup(key, ep)       # final rollups for fast historic query

    def _flush_loop(self) -> None:
        period = min(max(0.05, self._interval / 4), threading.TIMEOUT_MAX)
        while not self._flush_stop.wait(period):
            try:
                self.flush_due()
            except Exception:                    # noqa: BLE001 — keep flushing
                log.exception("store writer: periodic flush failed")

    # -- ingest (the writer's own bus pump thread; flush_all/flush_due cross in)
    def feed(self, batch) -> None:
        """Buffer (and flush when due) a batch of readings. Never raises: a reading
        that cannot be ingested is counted in ``errors`` and logged at a limited
        rate, and a store failure only holds back its own source."""
        with self._buflock:
            now = self._clock()
            for r in batch:
                try:
                    self._ingest(r, now)
                except Exception:                # noqa: BLE001 — backstop for bad readings
                    self.errors += 1
                    self._bad_readings += 1
                    if self._bad_readings == 1 or self._bad_readings % 100 == 0:
                        log.exception("store writer: could not ingest a reading of %r "
                                      "(x%d)", getattr(r, "key", "?"), self._bad_readings)

    def _ingest(self, r, now) -> None:
        if getattr(r, "partial", False):
            return                               # preview frame — only complete scans
        if getattr(r, "status", 0) != 0:
            self.skipped_failed += 1             # status != 0 is a failed read, never
            return                               # data, even with a finite value
        v = r.value
        hub = getattr(r, "origin", "") == "hub"
        if isinstance(v, Trace):
            self._feed_trace(r.key, r.t, v, now, hub)
            return
        v = scalar_value(v)                      # bool → 0/1; numpy scalars → float
        if v is None:
            return                               # complex/text/image/timedelta: no scalar
        if not np.isfinite(v):
            return                               # a non-finite value is NOT data: NaN in
        #                                          `v` poisons min/max rollup buckets —
        #                                          absence (a coverage gap) is the one
        #                                          representation of "no data"
        key, t = r.key, float(r.t)
        if not np.isfinite(t):                   # not a sample: feed() counts it in
            raise ValueError(f"non-finite timestamp {t!r}")   # errors; checked before
        ep = self._admit(key, t, hub)            # _admit so it never becomes a key's
        if ep is None:                           # last accepted time (t < nan is False)
            return                               # out of order, rolls exhausted
        dq = self._pend.get(key)
        if dq is None:
            dq = self._pend[key] = deque()
        if not dq or dq[-1][0] != ep:            # a new epoch starts a new segment
            dq.append([ep, deque(), deque(), "hub" if hub else ""])
        seg = dq[-1]
        seg[1].append(t)
        seg[2].append(v)
        self._oldest.setdefault(key, now)
        pending = len(seg[1]) if len(dq) == 1 else sum(len(s[1]) for s in dq)
        if pending > self._max_pending:
            pending = self._drop_oldest(key, dq, pending - self._max_pending)
        if pending >= self._chunk or now - self._oldest[key] >= self._interval:
            self._flush_key(key, now)

    def _drop_oldest(self, key, dq, over) -> int:
        """Drop ``key``'s ``over`` oldest pending samples to hold it at max_pending
        (only reachable while its appends keep failing); returns the pending count."""
        if key not in self._dropping:
            self._dropping.add(key)
            log.error("store writer: %r cannot be written and holds %d unflushed "
                      "samples; dropping the oldest until it recovers", key, self._max_pending)
        self.dropped += over
        while over > 0:
            ep, tb, vb, _origin = dq[0]
            k = min(over, len(tb))
            for _ in range(k):
                tb.popleft()
                vb.popleft()
            over -= k
            if not tb:
                dq.popleft()
                self._segment_done(key, ep)
        return self._max_pending

    def _admit(self, key, t, hub=False):
        """The clock-step policy: the epoch a reading of ``key`` stamped ``t``
        goes to, or None to drop it. Call only for a reading that passed the
        failed/non-finite filters. The policy runs per stream (key, hub): a
        hub-origin reading is ordered against the key's earlier hub-origin
        readings only, and goes to the stream's own epochs (see _epoch_for).
        ``t`` strictly before the stream's last accepted time rolls the stream
        to a new epoch (while it has rolls left: one more clock_steps, a warning
        with the step, the closed epoch queued for its final rollup) or, with no
        rolls left, is dropped (one more ooo_dropped, logged at a limited rate).
        An accepted reading becomes the stream's last."""
        sk = (key, bool(hub))
        base = self._epoch_for(hub)
        last = self._last_t.get(sk)
        if last is not None and t < last:
            k = self._rolls.get(sk, 0)
            if k >= self._max_rolls:
                self.ooo_dropped += 1
                if sk not in self._ooo_keys or self.ooo_dropped % 1000 == 0:
                    self._ooo_keys.add(sk)
                    log.warning("store writer: %r stepped back %.3f s after %d epoch "
                                "roll(s); dropping its out-of-order readings (x%d in all)",
                                key, last - t, k, self.ooo_dropped)
                return None
            k += 1
            self._rolls[sk] = k
            old = self._key_epoch.get(sk, base)
            new = self._key_epoch[sk] = f"{base}-c{k}"
            self.clock_steps += 1
            log.warning("store writer: the clock of %r stepped back %.3f s; continuing "
                        "it in epoch %r (roll %d of %d)", key, last - t, new, k,
                        self._max_rolls)
            self._close_epoch(key, old)
        self._last_t[sk] = t
        return self._key_epoch.get(sk, base)

    def _close_epoch(self, key, ep) -> None:
        """``key`` left scalar epoch ``ep`` for good: queue its final rollup now
        if nothing of it is pending, else once its pending segment is written
        (_segment_done). An epoch never written (or a trace key's) has none."""
        dq = self._pend.get(key)
        if dq and any(seg[0] == ep for seg in dq):
            self._closing.add((key, ep))
        elif (key, ep) in self._written:
            self._queue_rollup((key, ep))

    def _segment_done(self, key, ep) -> None:
        """``key``'s pending segment of ``ep`` left the deque (written, or dropped
        by the cap). A closed epoch has no other segment, so it is complete:
        queue its final rollup if any of it was written."""
        if (key, ep) in self._closing:
            self._closing.discard((key, ep))
            if (key, ep) in self._written:
                self._queue_rollup((key, ep))

    def _feed_trace(self, key, t, trace, now, hub=False) -> None:
        x = np.asarray(trace.x, dtype="f8")
        if len(x) == 0:
            return
        y = np.asarray(trace.y, dtype="f8")
        if y.size == 0 or not np.isfinite(y).any():
            self.skipped_failed += 1             # a failed sweep (no finite bin) is not
            return                               # data; checked before the axis compare
        #                                          so its fallback axis rolls no epoch
        t = float(t)
        if not np.isfinite(t):                   # as in _ingest: counted, never admitted
            raise ValueError(f"non-finite timestamp {t!r}")
        ep = self._admit(key, t, hub)            # before the axis compare: a dropped
        if ep is None:                           # scan leaves the axis state alone
            return
        sk = (key, bool(hub))                    # the axis is tracked per stream
        last = self._trace_x.get(sk)
        # A new config-epoch ONLY on a MEANINGFUL axis change (shape, or values
        # beyond tolerance). Real instruments (RGA) jitter the swept axis by tiny
        # floats every scan — an exact compare would roll a fresh epoch per scan,
        # fragmenting the store into one-scan epochs (ribbon dots, empty waterfall).
        if last is None or last.shape != x.shape \
                or not np.allclose(last, x, rtol=1e-4, atol=1e-6):
            self._trace_gen[sk] = self._trace_gen.get(sk, -1) + 1   # axis change
            self._trace_x[sk] = x
        dq = self._tpend.get(key)
        if dq is None:
            dq = self._tpend[key] = deque()
        dq.append((f"{ep}__t{self._trace_gen[sk]}", t, x, y, "hub" if hub else ""))
        if len(dq) > self._max_scans:            # only while its appends keep failing
            if key not in self._dropping:
                self._dropping.add(key)
                log.error("store writer: %r cannot be written and holds %d unflushed "
                          "scans; dropping the oldest until it recovers", key, self._max_scans)
            while len(dq) > self._max_scans:
                dq.popleft()
                self.dropped += 1
        self._flush_trace_key(key, now)

    # -- internals (call with _buflock held) ---------------------------------
    def _backing_off(self, key, now) -> bool:
        st = self._retry.get(key)
        return st is not None and now < st[1]

    def _failed(self, key, now, what) -> None:
        """Book a failed append of ``key``: back off min(30, 2**(k-1)) s after the
        k-th consecutive failure; log the first and every 100th. ``k`` grows
        without bound; the exponent is clamped before the power is taken
        (2.0 ** 1024 overflows a float), so the delay stays capped at 30 s."""
        k = self._retry.get(key, (0, 0.0))[0] + 1
        self._retry[key] = (k, now + min(_BACKOFF_MAX, 2.0 ** min(k - 1, 16)))
        self.errors += 1
        if k == 1 or k % 100 == 0:
            log.warning("store writer: %s of %r failed (x%d in a row); its data stays "
                        "pending and is retried with backoff", what, key, k,
                        exc_info=True)

    def _recovered(self, key) -> None:
        self._dropping.discard(key)
        st = self._retry.pop(key, None)
        if st is not None:
            log.info("store writer: %r recovered after %d failed append(s)", key, st[0])

    def _flush_key(self, key, now, force=False) -> bool:
        """Append ``key``'s pending segments, oldest first, each to its own epoch.
        Returns True when nothing is left pending. While the key backs off after
        a failure this is a no-op returning False, unless ``force``. A failed
        append keeps its segment (and everything after it) for the next attempt;
        the store's commit-n-last append makes that retry exact."""
        dq = self._pend.get(key)
        if not dq:
            return True
        if self._disk_paused(now):               # the free-space floor: nothing is written
            return False
        if not force and self._backing_off(key, now):
            return False
        while dq:
            ep, tb, vb, origin = dq[0]
            try:
                self._declare(key, trace=False)
                self._capture_device(key, tb[0])     # provenance alongside the data
                self.store.append(key, np.fromiter(tb, dtype="f8", count=len(tb)),
                                  np.fromiter(vb, dtype="f8", count=len(vb)), epoch=ep,
                                  origin=origin)
            except Exception:                        # noqa: BLE001 — isolate this key
                self._failed(key, now, "append")
                return False
            dq.popleft()
            self._wrote(key, ep, len(tb))
            self._segment_done(key, ep)
        self._oldest.pop(key, None)
        self._recovered(key)
        return True

    def _flush_trace_key(self, key, now, force=False) -> bool:
        """Append ``key``'s pending scans in order; the same contract as _flush_key."""
        dq = self._tpend.get(key)
        if not dq:
            return True
        if self._disk_paused(now):               # the free-space floor: nothing is written
            return False
        if not force and self._backing_off(key, now):
            return False
        while dq:
            ep, t, x, y, origin = dq[0]
            try:
                self._declare(key, trace=True)
                self._capture_device(key, t)         # provenance alongside the data
                self.store.append_trace(key, t, x, y, epoch=ep, origin=origin)
            except Exception:                        # noqa: BLE001 — isolate this key
                self._failed(key, now, "scan append")
                return False
            dq.popleft()
            self._live.add((key, ep))
        self._recovered(key)
        return True

    # -- source declaration (name, unit, dtype) -------------------------------
    def set_source_meta(self, meta: dict) -> None:
        """Latest declaration per source key (key -> {name, unit, dtype}), built
        on the GUI thread from the device descriptors. Persisted at the source's
        next flush (see _declare). A single reference swap, like
        set_device_records — safe to call concurrently with feed()."""
        self._source_meta = {str(k): dict(v or {}) for k, v in (meta or {}).items()}

    def _declare(self, key, trace: bool) -> None:
        """Declare ``key`` in the store at its first flush in this process, with
        its declared name, unit and dtype, and persist a later declaration that
        differs from the last one persisted (a unit switched, or the declaration
        arrived after the first flush) at the key's next flush. With no
        declaration a key keeps name = key, no unit and "scalar"/"trace".

        The dtype tag is set only when the store creates the source (it never
        changes there): "trace" for scans whatever the source declares (readers
        branch on it), else the declared token, with "float" (or none) stored as
        "scalar". A failed add_source raises (the flush keeps the data pending);
        a failed name/unit refresh is best-effort and retried at the next flush.
        Call with _buflock held."""
        m = self._source_meta.get(key)
        if key in self._known and self._meta_written.get(key) == m:
            return                                   # the hot path: nothing new
        d = m or {}
        name = str(d.get("name") or key)
        unit = str(d.get("unit") or "")
        if key not in self._known:
            dt = str(d.get("dtype") or "")
            dtype = "trace" if trace else ("scalar" if dt in ("", "float", "trace") else dt)
            self.store.add_source(key, name=name, unit=unit, dtype=dtype)
            self._known.add(key)
        if m is not None:
            try:                                     # an existing source's stale
                self.store.set_source_meta(key, name=name, unit=unit)   # name/unit
            except Exception:                        # noqa: BLE001 — never blocks data
                return
        self._meta_written[key] = m

    def _wrote(self, key, ep, n) -> None:
        """Rollup bookkeeping after ``n`` samples landed in scalar epoch ``ep``."""
        bk = (key, ep)
        self._written.add(bk)
        self._live.add(bk)
        c = self._since_rollup.get(bk, 0) + n
        if c >= self._rollup_every:
            c = 0
            self._queue_rollup(bk)               # O(epoch) work → the rollup worker,
            #                                      NEVER inline on the pump thread
        self._since_rollup[bk] = c

    def _queue_rollup(self, bk) -> None:
        with self._rollup_cv:
            if self._rollup_stop:
                return                           # stop() finalizes every written epoch
            if self._rollup_thread is None:
                self._rollup_thread = threading.Thread(
                    target=self._rollup_loop, name="fd-rollup", daemon=True)
                self._rollup_thread.start()
            if bk not in self._rollup_due:
                self._rollup_due.append(bk)
            self._rollup_cv.notify()

    def _rollup_loop(self) -> None:
        while True:
            with self._rollup_cv:
                while not self._rollup_due and not self._rollup_stop:
                    self._rollup_cv.wait()
                if self._rollup_due:
                    key, ep = self._rollup_due.pop(0)
                else:                            # stopping and fully drained
                    return
            self._rollup(key, ep)

    def _rollup(self, key, epoch) -> None:
        """Rebuild one scalar epoch's rollups. A failure only costs query speed
        (query falls back to raw-bucketing); it is counted and logged."""
        try:
            self.store.finalize_rollups(key, epoch)
        except Exception:                        # noqa: BLE001 — never kill the worker
            self.rollup_errors += 1
            log.warning("store writer: rollup of %r epoch %r failed (x%d)", key, epoch,
                        self.rollup_errors, exc_info=self.rollup_errors == 1)

    # -- cross-thread entry points -------------------------------------------
    def flush_due(self, now=None) -> None:
        """Flush every key whose oldest pending sample is at least flush_interval
        old, and retry every key with pending scans (both respect the backoff).
        Run by the fd-store-flush thread, so a quiet source's tail is persisted
        without waiting for its next reading."""
        with self._buflock:
            now = self._clock() if now is None else now
            for key, t0 in list(self._oldest.items()):
                if now - t0 >= self._interval:
                    self._flush_key(key, now)
            for key, dq in list(self._tpend.items()):
                if dq:
                    self._flush_trace_key(key, now)

    def flush_all(self) -> list:
        """Write everything pending now, ignoring the backoff. Tries EVERY key and
        never raises; returns the keys that still could not be written (their
        data stays pending)."""
        failed = []
        with self._buflock:
            now = self._clock()
            for key in list(self._pend):
                if not self._flush_key(key, now, force=True):
                    failed.append(key)
            for key in list(self._tpend):
                if not self._flush_trace_key(key, now, force=True) and key not in failed:
                    failed.append(key)
        return failed

    def stats(self) -> dict:
        """Diagnostics: pending samples/scans, the keys currently failing, and the
        counters. Store errors are counted here, not in the bus pump's stats."""
        with self._buflock:
            return {
                "pending": sum(len(seg[1]) for dq in self._pend.values() for seg in dq),
                "pending_scans": sum(len(dq) for dq in self._tpend.values()),
                "failing_keys": sorted(self._retry),
                "errors": self.errors,
                "dropped": self.dropped,
                "skipped_failed": self.skipped_failed,
                "clock_steps": self.clock_steps,
                "ooo_dropped": self.ooo_dropped,
                "rollup_errors": self.rollup_errors,
                "low_disk": self._low_disk,
                "free_bytes": self._disk_free,
                "floor_bytes": self._floor,
            }

    # -- retention: the free-space floor + the epochs a prune must leave alone -----
    def _disk_paused(self, now) -> bool:
        """True while the store's disk is below the free-space floor: no append runs
        (pending data waits; past the pending cap the oldest is dropped and counted,
        as for a failing store), ``stats()['low_disk']`` is set for the app's red
        label, and the flag clears only above floor + margin. The disk is asked at
        most every _DISK_CHECK_S of the writer's clock; a check that fails keeps the
        previous verdict."""
        if not self._store_path or self._floor <= 0:
            return False
        if now >= self._disk_next:
            self._disk_next = now + _DISK_CHECK_S
            try:
                free = retention.free_bytes(self._store_path)
            except OSError:
                report(log, "store disk check", key=self._store_path)
            else:
                self._disk_free = free
                if not self._low_disk and free < self._floor:
                    self._low_disk = True
                    log.warning("store writer PAUSED: %s free on %s, below the %s floor; "
                                "nothing is written until %s is free (File > Manage data "
                                "storage)", retention.fmt_bytes(free), self._store_path,
                                retention.fmt_bytes(self._floor),
                                retention.fmt_bytes(self._resume_at))
                elif self._low_disk and free >= self._resume_at:
                    self._low_disk = False
                    log.info("store writer resumed: %s free on %s",
                             retention.fmt_bytes(free), self._store_path)
        return self._low_disk

    def live_epochs(self) -> set:
        """(key, epoch) pairs a prune must not delete: every epoch this writer has
        appended to in this process, plus the ones its pending data is headed for."""
        with self._buflock:
            live = set(self._live)
            live |= {(k, seg[0]) for k, dq in self._pend.items() for seg in dq}
            live |= {(k, sc[0]) for k, dq in self._tpend.items() for sc in dq}
        return live
