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

    def __init__(self, channel, token: str = "", timeout: float = _TIMEOUT,
                 coverage_ttl: float = 3.0, reads=None,
                 bulk_timeout: float = _BULK_TIMEOUT,
                 page_values: int = _PAGE_VALUES):
        self.stub = rpc.StoreStub(channel)
        self.token = token
        self.timeout = timeout                       # per RPC: display + prefetch pages
        self.bulk_timeout = bulk_timeout             # per RPC: export + pin pages
        self.page_values = int(page_values)          # values one ReadRaw page may carry
        self._dtypes = None                          # cached {key: dtype} catalog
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
        answer (§21.2)."""
        ent = self._cov_cache.get(series)
        now = time.monotonic()
        if ent is not None and now - ent[0] < self._cov_ttl:
            return ent[1]                            # warm cache → both paths
        if threading.current_thread() is not threading.main_thread():
            return self._fetch_coverage_blocking(series, ent)   # worker → fresh, may block
        self._refresh_coverage_async(series)         # GUI thread → stale now, refresh bg
        return ent[1] if ent is not None else _Unknown()

    def _fetch_coverage_blocking(self, series, ent) -> list:
        """The synchronous GetCoverage → cache update (the accurate path). Serves
        the last-known intervals if the hub is unreachable rather than raising
        (an empty `_Unknown` when nothing was known before)."""
        asked = time.monotonic()
        try:
            cov = self._coverage_rpc(series)
        except Exception as exc:                     # noqa: BLE001 (hub down → last known)
            _warn_limited("coverage", "hub coverage(%s) failed, serving the last "
                          "known: %s", series, exc)
            if ent is not None and not isinstance(ent[1], _Unknown):
                cov = ent[1]                         # the last known answer
            else:
                cov = _Unknown(slow=time.monotonic() - asked >= _SLOW_RPC)
        self._cov_cache[series] = (time.monotonic(), cov)
        return cov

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
        with self._cov_lock:
            if series in self._cov_inflight:
                return ent[1]                        # being asked right now
            self._cov_inflight.add(series)
        try:
            return self._fetch_coverage_blocking(series, self._cov_cache.get(series))
        finally:
            with self._cov_lock:
                self._cov_inflight.discard(series)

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
        try:
            cov = self._coverage_rpc(series)
        except Exception as exc:                     # noqa: BLE001 — "no answer", told
            took = time.monotonic() - asked
            _warn_limited("coverage", "hub coverage(%s) failed, serving the last "
                          "known: %s", series, exc)
            ent = self._cov_cache.get(series)
            last = ent[1] if ent is not None and not isinstance(ent[1], _Unknown) \
                else _Unknown(slow=took >= _SLOW_RPC)
            self._cov_cache[series] = (time.monotonic(), last)
            return None, took
        finally:
            with self._cov_lock:
                self._cov_inflight.discard(series)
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

    def _refresh_coverage_async(self, series) -> None:
        """Fetch coverage in the background + update the cache. Deduped per series
        (`_cov_inflight`, kept even under ReadService: it prevents a burst of
        GUI-thread partitions submitting concurrent GetCoverage RPCs that would
        hog both pool workers on a slow hub — key supersession alone would allow
        that). Rides the ReadService (§21.4: UI-initiated reads never spawn ad-hoc
        threads); without one (tests / headless) a daemon thread is the documented
        fallback so the GUI-thread caller still never blocks."""
        with self._cov_lock:
            if series in self._cov_inflight:
                return
            self._cov_inflight.add(series)

        def work():
            try:
                self._fetch_coverage_blocking(series, self._cov_cache.get(series))
            finally:
                with self._cov_lock:
                    self._cov_inflight.discard(series)

        if self._reads is not None:
            # the cache update IS the delivery (the next coverage() call serves
            # it) — no on_result marshal needed. The key namespaces hub-coverage
            # refreshes away from other ReadService users.
            self._reads.call(work, key="hub-cov:" + str(series))
        else:
            threading.Thread(target=work, name="hub-cov-refresh",
                             daemon=True).start()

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

    def sources(self) -> list:
        """[(key, name, unit, dtype)] the hub holds — for the historic catalog."""
        try:
            resp = self.stub.ListSources(pb.SourcesRequest(token=self.token),
                                         timeout=self.timeout)
            srcs = [(s.key, s.name, s.unit, s.dtype) for s in resp.sources]
            self._dtypes = {k: dt for k, _n, _u, dt in srcs}   # refresh dtype cache
            return srcs
        except Exception:                            # noqa: BLE001 — empty, reported
            report(log, "hub ListSources")
            return []

    def source_dtype(self, series) -> str:
        if self._dtypes is None:
            self.sources()                           # one ListSources, then cached
        return (self._dtypes or {}).get(str(series), "scalar")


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
