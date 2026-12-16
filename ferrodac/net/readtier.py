"""Hub-as-resolver-tier — the READ side of the data plane (DESIGN §12.1).

`HubReadTier` adapts the hub's `Store` service (ListSources / GetCoverage /
Query / ReadRaw) to the local resolver's tier protocol (`coverage(series)` +
`query(series, t0, t1, max_points)`), so the hub becomes the **farthest** tier:
local RAM and the local store win where they overlap; the hub fills in history
the client doesn't have locally (e.g. after the local store was wiped, or on a
viewer that never acquired). The display paths (coverage, query, read_raw,
read_raw_trace) are synchronous + short-timeout + error→empty, so a slow/absent
hub degrades to "no remote coverage" instead of freezing the UI. The chart
display read (Resolver.query_display, DESIGN §22 I-14) asks for the checked twins
instead, `coverage_known` and `query_strict`, which RAISE rather than pass a
failure off as "no data here"; every other caller keeps error→empty.

The hub's source catalog (ListSources: each source's dtype) is fetched OFF the
GUI thread only (`refresh_catalog`: at connect, on the controller's timer, and
for a key the catalog does not list yet), one fetch at a time; a failed fetch
holds the next one back (a growing backoff), never retried per call, except that
the first answer the hub gives afterwards (a coverage read) asks again at once,
once per failure streak. A good answer is merged into the known dtypes.
`source_dtype` answers from that cache and never calls the hub on the GUI thread:
a key it does not know yet reads "scalar" (the resolver asks the local tiers
first) and `dtype_pending` says so, so a waterfall routed before the catalog
landed is backfilled again once it does (ChartFeed.recheck_dtypes). A field
stall (2026-12-16): a project switch ran one blocking ListSources per hub route
on the GUI thread, 49 s on an overloaded hub.

A GetCoverage that sat on its deadline marks the hub SLOW: for a short, growing
hold every coverage read (any thread) serves the last known answer at once
(`_Unknown` where there is none, so a display read still reads "not known",
I-14) instead of waiting the deadline again; once the hold runs out ONE reader
asks again (the probe; a worker waits for it, the GUI thread asks in the
background) while the others keep the last known, and the first answer ends the
hold (`_slow_gate`). Exports keep their own blocking `coverage_strict`.

Full-res reads are PAGED (`_read_paged`): every ReadRaw asks for at most
`page_values` values, and a window the hub counts over that is split in time and
read piece by piece, so no window is too big for one response. The strict reads
(`read_raw_strict` for the prefetcher, `read_raw_bulk` with a longer per-page
timeout for export and pin, the trace twins, `coverage_strict`) RAISE on a
failure, `HubReadError`, instead of passing it off as "no data".

Qt-free; degrades to a no-op import if grpcio is missing.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

import numpy as np

from ..core.errors import report
from . import GRPC_AVAILABLE

log = logging.getLogger("ferrodac.readtier")

if GRPC_AVAILABLE:
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

_TIMEOUT = 4.0          # seconds; a read tier must never hang the GUI thread
_BULK_TIMEOUT = 30.0    # seconds per page / coverage call for export and pin (workers)
_PAGE_VALUES = 500_000  # values one ReadRaw page may carry (samples, or scans x bins)
_MAX_DEPTH = 30         # page splits before a window is read unpaged (see _read_paged)
_MAX_SPLIT = 64         # sub-windows one refused page splits into
_WARN_EVERY = 60.0      # seconds between two warnings of one swallowed-failure kind
_UNKNOWN_RECHECK = 1.0  # seconds: coverage_known re-asks a hub that sat on a GetCoverage
_FAILED_RECHECK = 0.2   # seconds: ... and one that failed fast (under the first chart
#                         retry's 250 ms, so a retry still sees a hub that answers again)
_SLOW_RPC = 0.5         # seconds: a failed GetCoverage this slow sat on its deadline
#                         (or 80 % of a shorter deadline)
_SLOW_HOLD = 1.0        # seconds: after one, coverage serves the last known this long
_SLOW_HOLD_MAX = 15.0   # ... doubling per probe that sits on its deadline too, to this
_CATALOG_REFRESH = 600.0  # seconds: a loaded hub catalog is asked again this often (it
#                           mainly finds channels other benches added; on the hub one
#                           ListSources reads every source's attrs, ~2 reads per source)
_CATALOG_MISS = 15.0    # seconds: a key the catalog does not list asks again this often
_CATALOG_BACKOFF = 5.0  # seconds: after a failed ListSources, wait this long (doubling
_CATALOG_BACKOFF_MAX = 60.0  # per failure, to this) before the next one


class HubReadError(RuntimeError):
    """A hub read failed: the RPC errored or the hub refused the window. Raised
    by the strict reads, never by the display paths, so a caller can tell a
    failure from a window that holds no data. ``series`` and ``span`` (t0, t1)
    name what could not be read when the read knows it (the export check names
    them to the user, store.exportcheck); None otherwise."""

    def __init__(self, msg: str = "", *, series=None, span=None):
        super().__init__(msg)
        self.series = None if series is None else str(series)
        self.span = None if span is None else (float(span[0]), float(span[1]))


class _Unknown(list):
    """An empty coverage that means "the hub has not said": no answer yet (the GUI
    thread's cold cache), or a GetCoverage that failed with nothing known before.
    It IS an empty list, so coverage() reads exactly as it always did for every
    caller; only coverage_known() tells it from a real "no data" answer. `slow`:
    the failed GetCoverage behind it sat on its deadline (a hung hub)."""

    def __init__(self, slow: bool = False):
        super().__init__()
        self.slow = slow


_warned: dict = {}                       # kind -> monotonic time of its last warning
_warned_lock = threading.Lock()


def _warn_limited(kind: str, msg: str, *args) -> None:
    """log.warning, at most once per _WARN_EVERY seconds per ``kind`` (a down
    hub fails every read; one line a minute says so without flooding the log)."""
    now = time.monotonic()
    with _warned_lock:
        last = _warned.get(kind)
        if last is not None and now - last < _WARN_EVERY:
            return
        _warned[kind] = now
    log.warning(msg, *args)


def _rpc_error(what: str, exc: Exception, series=None, span=None) -> HubReadError:
    """A HubReadError naming the read and the RPC status (when it has one), with the
    series and span it failed on (HubReadError.series / .span) when given."""
    code = getattr(exc, "code", None)
    details = getattr(exc, "details", None)
    if callable(code) and callable(details):
        try:
            return HubReadError(f"{what}: {code().name}: {details()}",
                                series=series, span=span)
        except Exception:                            # noqa: BLE001 — a bare RpcError
            pass
    return HubReadError(f"{what}: {exc}", series=series, span=span)


class HubReadTier:
    """Resolver tier backed by the hub's Store service (read side)."""

    # The catalog and slow-hub state. Class defaults, so a tier built without
    # __init__ (the tests fake the stub that way) starts empty; every change is made
    # under _cov_lock and rebinds (never mutates) what a reader may hold.
    _dtypes = None              # {key: dtype} of the last good ListSources, else None
    _cat_ok_at = None           # monotonic time of that ListSources
    _cat_retry_at = 0.0         # no ListSources before this (a failure's backoff)
    _cat_backoff = 0.0          # the backoff the last failure set (0: none since a good one)
    _cat_busy = None            # threading.Event of the ListSources in flight, else None
    _cat_missed = frozenset()   # keys looked up, not listed, since the last fetch began
    _cat_absent = frozenset()   # keys a good fetch was asked for and did not list
    _cat_failed_at = 0.0        # monotonic time the last failed ListSources came back
    _cat_early = False          # a failure streak's ONE early retry is still to use: the
    #                             first answer the hub gives after it asks again at once
    on_catalog: Callable[[list | None], None] | None = None
    #                             (srcs, or None when it failed) after each ListSources,
    #                             on the thread that made it (HubController marshals)
    _slow_until = 0.0           # coverage: the hub sat on a deadline; held until this
    _slow_hold = 0.0            # the current hold (0: the hub is not held as slow)
    _slow_probe = False         # the hold's probe (one GetCoverage) is in flight
    _hub_ok_at = 0.0            # monotonic time the hub last answered (coverage, catalog)

    def __init__(self, channel, token: str = "", timeout: float = _TIMEOUT,
                 coverage_ttl: float = 3.0, reads=None,
                 bulk_timeout: float = _BULK_TIMEOUT,
                 page_values: int = _PAGE_VALUES):
        self.stub = rpc.StoreStub(channel)
        self.token = token
        self.timeout = timeout                       # per RPC: display + prefetch pages
        self.bulk_timeout = bulk_timeout             # per RPC: export + pin pages
        self.page_values = int(page_values)          # values one ReadRaw page may carry
        self._cov_ttl = coverage_ttl
        self._cov_cache: dict = {}                   # series -> (monotonic_ts, intervals)
        self._cov_inflight: set = set()              # series with a bg refresh running
        self._cov_lock = threading.Lock()
        # ReadService (store.asyncread) — background coverage refreshes ride its
        # worker pool per §21.4 (no ad-hoc threads at call sites). None (headless /
        # tests / degraded startup) falls back to a daemon thread.
        self._reads = reads

    # -- tier protocol (same shape as RamTier / ZarrStore) -------------------
    def coverage(self, series) -> list:
        """Remote coverage, non-blocking ON THE GUI THREAD. The resolver consults
        every tier's coverage when it partitions a window (query / read_raw /
        read_raw_trace / knows) — and that runs on the GUI thread per play tick and
        per redraw (chartfeed.reconcile, replay._render). A synchronous GetCoverage
        there (multi-second worst case over gRPC) freezes the UI (the watchdog
        stalls seen with a connected hub). So on the GUI (main) thread serve the
        cached value immediately (or [] before the first refresh) and refresh in
        the BACKGROUND. A WORKER thread — the async read facade, analysis — still
        BLOCKS for a fresh value: it needs accuracy for data trust and can afford to
        wait (an export goes further: coverage_strict, which raises rather than
        serving the last known). GUI correctness holds because a local tier that
        also covers the window wins the partition regardless of the hub's stale
        answer (§21.2). A hung hub bounds the wait: once a GetCoverage sat on its
        deadline, every reader is served the last known AT ONCE for the slow hold
        (_slow_gate) instead of waiting the deadline per series and per read
        (DESIGN §22.3: every chart read waited ~4 s)."""
        ent = self._cov_cache.get(series)
        now = time.monotonic()
        if ent is not None and now - ent[0] < self._cov_ttl:
            return ent[1]                            # warm cache → both paths
        gate = self._slow_gate()
        if gate == "hold":
            return self._held(ent)                   # a hung hub: the last known, now
        probe = gate == "probe"
        if threading.current_thread() is not threading.main_thread():
            try:                                     # worker → fresh, may block
                return self._fetch_coverage_blocking(series, ent, probe=probe)
            finally:
                if probe:
                    self._end_probe()
        self._refresh_coverage_async(series, probe=probe)   # GUI → stale now, bg refresh
        return self._held(ent) if probe else (ent[1] if ent is not None else _Unknown())

    def _fetch_coverage_blocking(self, series, ent, probe: bool = False) -> list:
        """The synchronous GetCoverage → cache update (the accurate path). Serves
        the last-known intervals if the hub is unreachable rather than raising
        (an empty `_Unknown` when nothing was known before)."""
        asked = time.monotonic()
        try:
            cov = self._coverage_rpc(series)
        except Exception as exc:                     # noqa: BLE001 (hub down → last known)
            _warn_limited("coverage", "hub coverage(%s) failed, serving the last "
                          "known: %s", series, exc)
            slow = time.monotonic() - asked >= min(_SLOW_RPC, 0.8 * self.timeout)
            self._note_coverage_rpc(slow=slow, probe=probe, asked=asked)
            if ent is not None and not isinstance(ent[1], _Unknown):
                cov = ent[1]                         # the last known answer
            else:
                cov = _Unknown(slow=slow)
        else:
            self._note_coverage_rpc(slow=False, probe=probe, asked=asked, answered=True)
        self._cov_cache[series] = (time.monotonic(), cov)
        return cov

    # -- a hung hub: hold coverage reads instead of waiting every deadline -----
    def _note_coverage_rpc(self, slow: bool, probe: bool = False,
                           asked: float = 0.0, answered: bool = False) -> None:
        """A GetCoverage (sent at ``asked``) ended. One that sat on its deadline
        (``slow``) holds the hub as slow: _SLOW_HOLD after the first, doubled (to
        _SLOW_HOLD_MAX) each time the hold's probe sits on its deadline too; other
        reads that were already waiting when the hold began only extend it, and
        one sent before the hub's last answer says nothing new (it does not hold
        a hub that answers again). An answer, or a failure that came back at once
        (nothing waits on it), ends the hold.

        An answer sent after a failed catalog fetch also ends that fetch's backoff,
        ONCE per failure streak (_cat_early): the catalog is asked again at once, so
        a hub that recovers names its sources' dtypes within moments, not after a
        backoff of up to a minute; a hub that answers coverage but still not
        ListSources is asked at the backoff's pace after that one retry."""
        now = time.monotonic()
        news = ""                                    # "slow": the hold began; "ok": ended
        retry_catalog = False
        with self._cov_lock:
            was = self._slow_hold
            if answered:
                self._hub_ok_at = max(self._hub_ok_at, asked)
                if self._cat_early and asked >= self._cat_failed_at:
                    self._cat_early, self._cat_retry_at = False, 0.0
                    retry_catalog = True
            if slow and asked < self._hub_ok_at:
                pass                                 # stale: the hub answered since
            elif slow:
                if probe and was:
                    hold = min(_SLOW_HOLD_MAX, 2.0 * was)
                else:
                    hold = max(was, _SLOW_HOLD)
                self._slow_hold = hold
                self._slow_until = max(self._slow_until, now + hold)
                news = "" if was else "slow"
            elif self._slow_hold:
                self._slow_hold, self._slow_until = 0.0, 0.0
                news = "ok"
        if news == "slow":
            _warn_limited("coverage-slow", "the hub sat on a coverage request for "
                          "its whole deadline; coverage serves the last known "
                          "answer until it answers again")
        elif news == "ok":
            log.info("the hub answers coverage requests again")
        if retry_catalog:
            log.info("the hub answers again: asking for its source catalog now")
            self.refresh_catalog()

    def _slow_gate(self) -> str:
        """Is the hub held as slow? "" no (ask it as usual); "hold": serve the last
        known now (_held), no RPC; "probe": the hold ran out and THIS caller asks
        the hub once (the caller must _end_probe), every other one holds meanwhile."""
        if not self._slow_hold:                      # the common case: no lock
            return ""
        with self._cov_lock:
            if not self._slow_hold:
                return ""
            if self._slow_probe or time.monotonic() < self._slow_until:
                return "hold"
            self._slow_probe = True
            return "probe"

    def _end_probe(self) -> None:
        with self._cov_lock:
            self._slow_probe = False

    @staticmethod
    def _held(ent) -> list:
        """What a held read serves: the last known answer, else an `_Unknown`
        (coverage() reads it as [], coverage_known raises: I-14)."""
        if ent is not None and not isinstance(ent[1], _Unknown):
            return ent[1]
        return _Unknown(slow=True)

    def _coverage_rpc(self, series) -> list:
        """One GetCoverage at the display timeout → [(t0, t1)]; raises on failure."""
        resp = self.stub.GetCoverage(
            pb.CoverageRequest(source=str(series), token=self.token),
            timeout=self.timeout)
        return [(iv.t0, iv.t1) for iv in resp.intervals]

    def coverage_known(self, series) -> list:
        """coverage() for the chart DISPLAY read (Resolver.query_display, DESIGN
        §22 I-14): the same answer, but a coverage the hub has not given (nothing
        known yet, or a GetCoverage that failed with nothing known before) RAISES
        HubReadError instead of reading as "no data here". Off the GUI thread a
        cached failure is asked again by the next display read (not held back by
        the 3 s TTL, so a retry sees a hub that answers again), by ONE caller at
        a time: while another read is asking, it raises at once. A failure that
        sat on its deadline (a hung hub) is not asked again for _UNKNOWN_RECHECK
        — each such GetCoverage holds one of the ReadService's two workers for
        the RPC timeout, and base, detail and their retries would otherwise ask
        on every read and starve the local reads. On the GUI thread it raises
        and refreshes in the background, as coverage() does."""
        ent = self._cov_cache.get(series)
        if (ent is not None and isinstance(ent[1], _Unknown)
                and threading.current_thread() is not threading.main_thread()):
            cov = self._recheck_unknown(series, ent)
        else:
            cov = self.coverage(series)
        if isinstance(cov, _Unknown):
            raise HubReadError(f"hub coverage of {series} is not known", series=series)
        return cov

    def _recheck_unknown(self, series, ent) -> list:
        """coverage_known's re-ask of a coverage the hub could not give (worker
        thread): the cached `_Unknown` while a fetch of the series is in flight, a
        slow failure is younger than _UNKNOWN_RECHECK or a fast one younger than
        _FAILED_RECHECK, else one blocking GetCoverage. Without the floor a hub that
        rejects fast (overloaded, an auth error) was asked again by every display
        read: 144 GetCoverage RPCs in a 2 s drag."""
        age = time.monotonic() - ent[0]
        if age < (_UNKNOWN_RECHECK if ent[1].slow else _FAILED_RECHECK):
            return ent[1]                            # asked moments ago
        gate = self._slow_gate()
        if gate == "hold":
            return ent[1]                            # a hung hub: not asked again now
        probe = gate == "probe"
        with self._cov_lock:
            if series in self._cov_inflight:
                if probe:
                    self._slow_probe = False
                return ent[1]                        # being asked right now
            self._cov_inflight.add(series)
        try:
            return self._fetch_coverage_blocking(series, self._cov_cache.get(series),
                                                 probe=probe)
        finally:
            with self._cov_lock:
                self._cov_inflight.discard(series)
                if probe:
                    self._slow_probe = False

    def coverage_strict(self, series) -> list:
        """Fresh remote coverage, BLOCKING up to bulk_timeout on any thread (export
        and pin run on workers), refreshing the cache. Raises HubReadError when the
        hub cannot answer: the caller decides what an unknown coverage means
        (cached_coverage holds the last known)."""
        try:
            resp = self.stub.GetCoverage(
                pb.CoverageRequest(source=str(series), token=self.token),
                timeout=self.bulk_timeout)
        except Exception as exc:                     # noqa: BLE001 — named, then raised
            raise _rpc_error(f"hub coverage of {series}", exc, series=series) from exc
        cov = [(iv.t0, iv.t1) for iv in resp.intervals]
        self._cov_cache[series] = (time.monotonic(), cov)
        return cov

    def cached_coverage(self, series) -> list:
        """The last-known remote coverage, however old ([] before the first
        answer). Never calls the hub."""
        ent = self._cov_cache.get(series)
        return list(ent[1]) if ent is not None else []

    # -- the chart completeness check (ui/chartcomplete.py, DESIGN §22 I-16) -----
    def coverage_fresh(self, series):
        """ONE GetCoverage now, past the TTL cache (worker thread; blocks up to the
        RPC timeout): the completeness check compares a chart's drawing with what
        the hub holds NOW, after the chart's read, so a cached answer from before
        the read will not do. ``(intervals, seconds it took)`` on an answer (cached
        for coverage() too), ``(None, seconds it took)`` when the hub did not answer
        — the cache then reads as a failed coverage() fetch leaves it (the last
        known, or the "not known" marker with its re-ask floor), so the display
        reads hold back exactly as after their own failed ask. ``(None, None)``:
        not asked — another ask of the series is in flight (`_cov_inflight`, as
        coverage_known's re-ask: a hung hub holds one read worker per series, not
        two). Never raises."""
        with self._cov_lock:
            if series in self._cov_inflight:
                return None, None                    # being asked right now
            self._cov_inflight.add(series)
        asked = time.monotonic()
        cov: "list | None" = None
        slow, took = False, 0.0
        try:
            cov = self._coverage_rpc(series)
        except Exception as exc:                     # noqa: BLE001 — "no answer", told
            took = time.monotonic() - asked
            _warn_limited("coverage", "hub coverage(%s) failed, serving the last "
                          "known: %s", series, exc)
            slow = took >= min(_SLOW_RPC, 0.8 * self.timeout)
            ent = self._cov_cache.get(series)
            last = ent[1] if ent is not None and not isinstance(ent[1], _Unknown) \
                else _Unknown(slow=slow)
            self._cov_cache[series] = (time.monotonic(), last)
        finally:
            with self._cov_lock:
                self._cov_inflight.discard(series)
        # the hub's health as every coverage read sees it (the slow hold, its end,
        # the catalog's early retry): told outside the lock, as _fetch_coverage_blocking
        if cov is None:
            self._note_coverage_rpc(slow=slow, asked=asked)
            return None, took
        self._note_coverage_rpc(slow=False, asked=asked, answered=True)
        self._cov_cache[series] = (time.monotonic(), cov)
        return list(cov), time.monotonic() - asked

    def coverage_last(self, series):
        """The coverage the hub last GAVE for ``series`` (a copy), or None when it
        never has (nothing cached, or only the "not known" marker of a failed ask).
        Never calls the hub."""
        ent = self._cov_cache.get(series)
        if ent is None or isinstance(ent[1], _Unknown):
            return None
        return list(ent[1])

    def _refresh_coverage_async(self, series, probe: bool = False) -> None:
        """Fetch coverage in the background + update the cache. Deduped per series
        (`_cov_inflight`, kept even under ReadService: it prevents a burst of
        GUI-thread partitions submitting concurrent GetCoverage RPCs that would
        hog both pool workers on a slow hub — key supersession alone would allow
        that). Rides the ReadService (§21.4: UI-initiated reads never spawn ad-hoc
        threads); without one (tests / headless) a daemon thread is the documented
        fallback so the GUI-thread caller still never blocks."""
        with self._cov_lock:
            if series in self._cov_inflight:
                if probe:                            # the one in flight probes too
                    self._slow_probe = False
                return
            self._cov_inflight.add(series)

        def work():
            try:
                self._fetch_coverage_blocking(series, self._cov_cache.get(series),
                                              probe=probe)
            finally:
                with self._cov_lock:
                    self._cov_inflight.discard(series)
                    if probe:
                        self._slow_probe = False

        try:
            if self._reads is not None:
                # the cache update IS the delivery (the next coverage() call serves
                # it) — no on_result marshal needed. The key namespaces hub-coverage
                # refreshes away from other ReadService users.
                self._reads.call(work, key="hub-cov:" + str(series))
            else:
                threading.Thread(target=work, name="hub-cov-refresh",
                                 daemon=True).start()
        except Exception:  # noqa: BLE001  # silent-ok: the read pool is shut down (app closing)
            with self._cov_lock:
                self._cov_inflight.discard(series)
                if probe:
                    self._slow_probe = False
            log.debug("hub coverage refresh not started", exc_info=True)

    def _query_rpc(self, series, t0, t1, max_points):
        resp = self.stub.Query(
            pb.QueryRequest(source=str(series), t0=float(t0), t1=float(t1),
                            max_points=int(max_points), token=self.token),
            timeout=self.timeout)
        return np.asarray(resp.x, dtype="f8"), np.asarray(resp.y, dtype="f8")

    def query(self, series, t0, t1, max_points=2000):
        try:
            return self._query_rpc(series, t0, t1, max_points)
        except Exception:                            # noqa: BLE001 — empty, reported
            report(log, "hub query", key=str(series))
            return np.array([]), np.array([])

    def query_strict(self, series, t0, t1, max_points=2000):
        """query() that RAISES HubReadError on a failed or timed-out Query instead
        of returning empty: the chart display read (Resolver.query_display) keeps
        what it drew and retries, where an empty answer would erase it (DESIGN §22
        I-14; the hub aborts INTERNAL for exactly this reason, service.py). The
        failure is reported as query() reports it (the same rate-limited WARNING and
        count): the display read keeps it as a failed span without a word, and a
        plot export missing a curve left nothing in the Log."""
        try:
            return self._query_rpc(series, t0, t1, max_points)
        except Exception as exc:                     # noqa: BLE001 — reported, then raised
            report(log, "hub query", key=str(series))
            raise _rpc_error(f"hub query of {series} [{t0!r}, {t1!r}]", exc) from exc

    # -- extras the resolver/replay can use ----------------------------------
    def read_raw(self, series, t0, t1):
        """Full-resolution scalars over the wire (for replay/analysis). Failure →
        empty (a read tier must never hang / raise into the resolver stitch); the
        failure is logged as a rate-limited warning. Export reads read_raw_bulk."""
        try:
            return self.read_raw_strict(series, t0, t1)
        except Exception as exc:                     # noqa: BLE001
            _warn_limited("read_raw", "hub read_raw(%s) failed, served empty: %s",
                          series, exc)
            return np.array([]), np.array([])

    def read_raw_strict(self, series, t0, t1):
        """Like read_raw but RAISES (HubReadError) on a failure instead of
        swallowing it to empty. The prefetcher needs this to tell a GENUINE no-data
        range (empty result, no error → mark it cached, play advances with a NaN
        break) from a transient FAILURE (raises → retry) — conflating them either
        freezes playback or silently skips data (§12.1). Paged (see _read_paged),
        each page bounded by the short `timeout`."""
        return self._read_paged(series, float(t0), float(t1), self.timeout)

    def read_raw_bulk(self, series, t0, t1):
        """read_raw_strict for the bulk readers (export, pin): the same pages, each
        given `bulk_timeout`, on a worker thread. Raises HubReadError."""
        return self._read_paged(series, float(t0), float(t1), self.bulk_timeout)

    def _raw_rpc(self, series, a, b, timeout, max_values):
        req = pb.RawRequest(source=str(series), t0=float(a), t1=float(b),
                            token=self.token, max_values=int(max_values))
        try:
            return self.stub.ReadRaw(req, timeout=timeout)
        except Exception as exc:                     # noqa: BLE001 — named, then raised
            raise _rpc_error(f"hub read of {series} [{a!r}, {b!r}]", exc,
                             series=series, span=(a, b)) from exc

    def _split(self, a, b, total) -> list:
        """The edges of the k equal-time sub-windows a refused [a, b] (holding
        ``total`` values) splits into: k sized so each page lands near 80 % of
        page_values, at most _MAX_SPLIT, at least 2."""
        k = math.ceil(total / (0.8 * max(1, self.page_values)))
        k = max(2, min(_MAX_SPLIT, k))
        return [a + (b - a) * i / k for i in range(k)] + [b]

    def _read_paged(self, series, a, b, timeout, depth=0):
        """(t, v) for [a, b], bounds inclusive, in pages of at most page_values.

        A page asks for max_values=page_values. The hub refuses a window over it
        with total_values > 0 and no data; the window is then split into k
        equal-time sub-windows, each read the same way (recursively). A window
        that cannot shrink (b <= a, or more than _MAX_DEPTH splits deep: a run of
        equal stamps larger than a page) is read once with max_values=0, under
        the hub's own cap. Sub-windows share their edges and both bounds are
        inclusive, so sub-page i > 0 drops its samples with t == its first edge:
        sub-page i-1 already holds every one of them. Each sample is therefore
        kept exactly once, in the order one unpaged read returns, equal stamps
        included. An old hub ignores max_values and answers in one response (or
        fails, RESOURCE_EXHAUSTED, past its message cap). Raises HubReadError."""
        resp = self._raw_rpc(series, a, b, timeout, self.page_values)
        if not (resp.total_values > 0 and len(resp.t) == 0):
            return np.asarray(resp.t, dtype="f8"), np.asarray(resp.v, dtype="f8")
        if b <= a or depth > _MAX_DEPTH:
            resp = self._raw_rpc(series, a, b, timeout, 0)
            if resp.total_values > 0 and len(resp.t) == 0:
                raise HubReadError(f"hub refused {series} [{a!r}, {b!r}] "
                                   f"({resp.total_values} samples) even unpaged",
                                   series=series, span=(a, b))
            return np.asarray(resp.t, dtype="f8"), np.asarray(resp.v, dtype="f8")
        edges = self._split(a, b, resp.total_values)
        ts, vs = [], []
        for i in range(len(edges) - 1):
            t, v = self._read_paged(series, edges[i], edges[i + 1], timeout, depth + 1)
            if i > 0 and len(t):
                keep = t != edges[i]                 # held by sub-page i-1
                t, v = t[keep], v[keep]
            if len(t):
                ts.append(t)
                vs.append(v)
        if not ts:
            return np.array([]), np.array([])
        return np.concatenate(ts), np.concatenate(vs)

    def read_raw_trace(self, series, t0, t1) -> list:
        """Full-resolution trace scans over the wire; failure → [] (see read_raw)."""
        try:
            return self.read_raw_trace_strict(series, t0, t1)
        except Exception as exc:                     # noqa: BLE001
            _warn_limited("read_raw_trace", "hub read_raw_trace(%s) failed, served "
                          "empty: %s", series, exc)
            return []

    def read_raw_trace_strict(self, series, t0, t1) -> list:
        """Trace scans, RAISING on failure (see read_raw_strict). list of
        (times[k], Y[k,m], x[m]) blocks (the swept axis differs per epoch): one
        block per hub epoch, however many pages it took (see _merge_epochs)."""
        return _merge_epochs(
            self._read_trace_paged(series, float(t0), float(t1), self.timeout))

    def read_raw_trace_bulk(self, series, t0, t1) -> list:
        """read_raw_trace_strict with bulk_timeout per page (export, pin)."""
        return _merge_epochs(
            self._read_trace_paged(series, float(t0), float(t1), self.bulk_timeout))

    def _trace_rpc(self, series, a, b, timeout, max_values):
        req = pb.RawRequest(source=str(series), t0=float(a), t1=float(b),
                            token=self.token, max_values=int(max_values))
        try:
            return self.stub.ReadRawTrace(req, timeout=timeout)
        except Exception as exc:                     # noqa: BLE001 — named, then raised
            raise _rpc_error(f"hub trace read of {series} [{a!r}, {b!r}]",
                             exc, series=series, span=(a, b)) from exc

    @staticmethod
    def _trace_blocks(resp) -> list:
        out = []
        for b in resp.blocks:
            m = int(b.m)
            t = np.asarray(b.t, dtype="f8")
            y = (np.asarray(b.y, dtype="f8").reshape(len(t), m)
                 if m and len(t) else np.zeros((len(t), m)))
            out.append((str(b.epoch), t, y, np.asarray(b.x, dtype="f8")))
        return out

    def _read_trace_paged(self, series, a, b, timeout, depth=0) -> list:
        """[(epoch, times, Y, x)] for [a, b], paged like _read_paged with the
        window's scans x bins as its size; sub-page i > 0 drops, in every block,
        the scans with t == its first edge. Raises HubReadError."""
        resp = self._trace_rpc(series, a, b, timeout, self.page_values)
        if not (resp.total_values > 0 and len(resp.blocks) == 0):
            return self._trace_blocks(resp)
        if b <= a or depth > _MAX_DEPTH:
            resp = self._trace_rpc(series, a, b, timeout, 0)
            if resp.total_values > 0 and len(resp.blocks) == 0:
                raise HubReadError(f"hub refused {series} [{a!r}, {b!r}] "
                                   f"({resp.total_values} values) even unpaged",
                                   series=series, span=(a, b))
            return self._trace_blocks(resp)
        edges = self._split(a, b, resp.total_values)
        out = []
        for i in range(len(edges) - 1):
            for ep, t, y, x in self._read_trace_paged(series, edges[i], edges[i + 1],
                                                      timeout, depth + 1):
                if i > 0 and len(t):
                    keep = t != edges[i]             # held by sub-page i-1
                    t, y = t[keep], y[keep]
                if len(t):
                    out.append((ep, t, y, x))
        return out

    # -- the hub's source catalog (ListSources) --------------------------------
    def sources(self) -> list:
        """[(key, name, unit, dtype)] the hub holds — for the historic catalog. ONE
        blocking ListSources, for a worker thread; it refreshes the dtype cache.
        A failure is reported and answered [] (and holds back the next background
        fetch, see refresh_catalog). The app fetches through refresh_catalog."""
        try:
            return self._fetch_catalog()
        except Exception:                            # noqa: BLE001 — empty, reported
            report(log, "hub ListSources")
            return []

    def _fetch_catalog(self, asked=frozenset()) -> list:
        """The one place a ListSources is made: the dtype cache, the backoff and
        the keys a good answer settled (``asked``: looked up before it began) are
        updated, then on_catalog is told (srcs, or None on a failure). Raises."""
        asked_at = time.monotonic()
        try:
            resp = self.stub.ListSources(pb.SourcesRequest(token=self.token),
                                         timeout=self.timeout)
            srcs = [(s.key, s.name, s.unit, s.dtype) for s in resp.sources]
        except Exception:
            with self._cov_lock:
                if not self._cat_backoff:            # a new failure streak: the hub's
                    self._cat_early = True           # next answer may retry at once
                self._cat_backoff = (min(_CATALOG_BACKOFF_MAX, 2.0 * self._cat_backoff)
                                     if self._cat_backoff else _CATALOG_BACKOFF)
                self._cat_failed_at = time.monotonic()
                self._cat_retry_at = self._cat_failed_at + self._cat_backoff
                self._cat_missed = self._cat_missed | asked   # the next fetch settles them
            self._tell_catalog(None)
            raise
        with self._cov_lock:
            # MERGED into what was known: a source's dtype never changes on the hub
            # (set once), so a short answer (a restarted hub whose store listing
            # failed) does not turn a known trace back into a placeholder "scalar"
            dts = dict(self._dtypes or {})
            dts.update((k, dt) for k, _n, _u, dt in srcs)
            self._dtypes = dts
            self._cat_ok_at = time.monotonic()
            self._cat_backoff, self._cat_retry_at = 0.0, 0.0
            self._cat_early = False
            self._cat_absent = frozenset((self._cat_absent | asked) - dts.keys())
            # keys looked up while it was in flight and listed by it are settled:
            # no miss fetch for them (a layout restored at connect looked up each)
            self._cat_missed = frozenset(self._cat_missed - dts.keys())
            # the hub answers: a coverage hold ends, and the failures cached while
            # it did not are asked again by the next read (the route backfills the
            # catalog triggers, ChartFeed.recheck_dtypes, read right after this)
            recovered = bool(self._slow_hold)
            self._slow_hold, self._slow_until = 0.0, 0.0
            self._hub_ok_at = max(self._hub_ok_at, asked_at)
            for key, ent in list(self._cov_cache.items()):
                if isinstance(ent[1], _Unknown) and self._cov_cache.get(key) is ent:
                    self._cov_cache.pop(key, None)
        if recovered:
            log.info("the hub answers again (its source catalog arrived)")
        self._tell_catalog(srcs)
        return srcs

    def _tell_catalog(self, srcs) -> None:
        cb = self.on_catalog
        if cb is not None:
            try:
                cb(srcs)
            except Exception:                        # noqa: BLE001 — an observer's bug
                report(log, "hub catalog observer")

    def _catalog_due(self, now: float, miss: bool) -> bool:
        """Is a ListSources due (caller holds _cov_lock)? Never while one is in
        flight or a failure's backoff runs; then when none has answered yet, when
        the catalog is _CATALOG_REFRESH old, or (``miss``: a key it does not list
        was looked up) _CATALOG_MISS old."""
        if self._cat_busy is not None or now < self._cat_retry_at:
            return False
        if self._dtypes is None or self._cat_ok_at is None:
            return True
        age = now - self._cat_ok_at
        return age >= (_CATALOG_MISS if miss else _CATALOG_REFRESH)

    def _catalog_begin(self):
        """Claim the fetch (caller holds _cov_lock): its done-Event and the keys it
        will settle."""
        ev = threading.Event()
        self._cat_busy = ev
        asked, self._cat_missed = self._cat_missed, frozenset()
        return ev, asked

    def _catalog_run(self, ev, asked) -> None:
        try:
            self._fetch_catalog(asked)
        except Exception:                            # noqa: BLE001 — reported
            report(log, "hub ListSources")
        finally:
            with self._cov_lock:
                if self._cat_busy is ev:
                    self._cat_busy = None
            ev.set()

    def refresh_catalog(self, miss: bool = False) -> bool:
        """Fetch the catalog in the BACKGROUND when one is due (_catalog_due):
        never blocks, any thread. Rides the ReadService (§21.4); a daemon thread
        without one. True when a fetch was started."""
        with self._cov_lock:
            # keys looked up and not listed wait for the (shorter) miss interval: the
            # controller's timer calls without ``miss``, and a waterfall's route looks
            # its key up only once
            miss = miss or bool(self._cat_missed)
            if not self._catalog_due(time.monotonic(), miss):
                return False
            ev, asked = self._catalog_begin()
        try:
            if self._reads is not None:
                self._reads.call(lambda: self._catalog_run(ev, asked),
                                 key=("hub-catalog", id(self)))
            else:
                threading.Thread(target=self._catalog_run, args=(ev, asked),
                                 name="hub-catalog", daemon=True).start()
        except Exception:  # noqa: BLE001  # silent-ok: the read pool is shut down (app closing)
            with self._cov_lock:
                if self._cat_busy is ev:
                    self._cat_busy = None
            ev.set()
            log.debug("hub catalog fetch not started", exc_info=True)
            return False
        return True

    def _await_catalog(self) -> None:
        """A WORKER with no catalog yet: run the due fetch here, or wait for the
        one in flight (one ListSources for every waiter); returns at once while a
        failure's backoff runs."""
        with self._cov_lock:
            ev = self._cat_busy
            mine = None
            if ev is None:
                if not self._catalog_due(time.monotonic(), miss=False):
                    return
                mine = self._catalog_begin()
        if mine is not None:
            self._catalog_run(*mine)
        elif ev is not None:
            ev.wait(self.timeout + 1.0)

    def settle_catalog(self) -> bool:
        """A WORKER about to act DURABLY on a dtype (the pin writes it into the local
        store, once and for good): wait for the ListSources in flight, else make one
        NOW, inside a failure's backoff too (a user-started task: one call, not one
        per source). Returns at once on the GUI thread. True when a catalog is in."""
        if threading.current_thread() is threading.main_thread():
            return self._dtypes is not None
        with self._cov_lock:
            ev = self._cat_busy
            mine = self._catalog_begin() if ev is None else None
        if mine is not None:
            self._catalog_run(*mine)
        elif ev is not None:
            ev.wait(self.timeout + 1.0)
        return self._dtypes is not None

    def has_catalog(self) -> bool:
        """A ListSources has answered since connect (cache only)."""
        return self._dtypes is not None

    def source_dtype(self, series) -> str:
        """The source's dtype from the hub's catalog. NEVER calls the hub on the
        GUI thread: a key the catalog does not list (or no catalog yet) reads
        "scalar" — the resolver asks the local tiers first — and a background
        fetch is asked for (refresh_catalog; not again for a key the last good
        fetch was asked for and did not list). A worker waits for the FIRST
        catalog (accuracy: the prefetcher picks the trace or scalar read by it),
        never for a retry inside a failure's backoff."""
        key = str(series)
        dts = self._dtypes
        if dts is not None and key in dts:
            return dts[key]
        if dts is None and threading.current_thread() is not threading.main_thread():
            self._await_catalog()
            dts = self._dtypes
            if dts is not None and key in dts:
                return dts[key]
        with self._cov_lock:
            if key in self._cat_absent:
                return "scalar"                      # asked, and not on the hub
            if key not in self._cat_missed:
                self._cat_missed = self._cat_missed | {key}
        self.refresh_catalog(miss=True)
        return "scalar"

    def dtype_pending(self, series) -> bool:
        """True while the hub may still name this source's dtype: no catalog has
        answered yet, or none listed or settled the key (it was looked up before a
        good fetch began, and that fetch did not list it). A "scalar" from
        source_dtype is then a placeholder. Cache only, never an RPC."""
        key = str(series)
        dts = self._dtypes
        return dts is None or (key not in dts and key not in self._cat_absent)


def _merge_epochs(blocks) -> list:
    """[(epoch, times, Y, x)] pages → [(times, Y, x)], one block per epoch: the
    pieces of one non-empty epoch are concatenated in page (time) order at the
    place of its first piece, so a paged read returns the blocks an unpaged read
    returns. A block without an epoch (an old hub) stays on its own."""
    out: list = []
    at: dict = {}                                    # epoch -> its index in out
    for ep, t, y, x in blocks:
        j = at.get(ep) if ep else None
        if j is None:
            if ep:
                at[ep] = len(out)
            out.append([[t], [y], x])
        else:
            out[j][0].append(t)
            out[j][1].append(y)
    return [(ts[0] if len(ts) == 1 else np.concatenate(ts),
             ys[0] if len(ys) == 1 else np.concatenate(ys), x)
            for ts, ys, x in out]
