"""The chart DISPLAY read: a failed hub read is not "no data" (DESIGN §22 I-14).

v1.4.0 field report (2026-12-15): after a Timeline load from the hub, a drawn
chart line vanished and came back. One mechanism: HubReadTier.query turns a
failed/timed-out Query into empty arrays, and a GetCoverage that fails with
nothing known before is cached as [] — so Resolver.query hands the chart "no
data" and the chart erases the curve.

The fix is opt-in and display-only: Resolver.query_display (ReadService.
query_display) returns ``(x, y, failed)``, using the hub tier's checked twins
``coverage_known`` / ``query_strict``. These tests pin both halves:

- the display read lists the spans a failing tier could not serve, and only
  those (a real recording gap is not a failure; a nearer tier covering the span
  makes the hub's answer irrelevant);
- every other caller of HubReadTier.coverage/query and Resolver.query (exports,
  analysis, procedures, the Timeline preview) gets exactly what it got before.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
import types

import numpy as np
import pytest

pytest.importorskip("grpc")

from ferrodac.net.readtier import HubReadError, HubReadTier  # noqa: E402
from ferrodac.store import Resolver, ZarrStore  # noqa: E402
from ferrodac.store.asyncread import ReadService  # noqa: E402

BASE = 1_000_000.0
KEY = "hub/p"


class _Stub:
    """The hub's Store service (GetCoverage + Query) over a real ZarrStore, with
    switches that make the next calls fail the way a 4 s deadline does."""

    def __init__(self, store):
        self.store = store
        self.fail_query = False
        self.fail_coverage = False
        self.coverage_calls = 0
        self.queries = []                              # (t0, t1, max_points) per Query

    def GetCoverage(self, req, timeout=None):          # noqa: N802 — gRPC stub API
        self.coverage_calls += 1
        if self.fail_coverage:
            raise TimeoutError("DEADLINE_EXCEEDED")
        return types.SimpleNamespace(intervals=[
            types.SimpleNamespace(t0=a, t1=b) for a, b in self.store.coverage(req.source)])

    def Query(self, req, timeout=None):                # noqa: N802
        self.queries.append((req.t0, req.t1, req.max_points))
        if self.fail_query:
            raise TimeoutError("DEADLINE_EXCEEDED")
        x, y = self.store.query(req.source, req.t0, req.t1, req.max_points or 2000)
        return types.SimpleNamespace(x=x, y=y)


def _store(t0, t1, key=KEY, dt=1.0):
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source(key, name=key)
    t = BASE + np.arange(t0, t1 + dt / 2, dt)
    st.append(key, t, 1.0 + 0.1 * np.sin(t / 30.0), epoch="e0")
    st.finalize_rollups(key)
    return st


def _tier(store):
    t = HubReadTier.__new__(HubReadTier)               # no channel: the stub is faked
    t.stub = _Stub(store)
    t.token = ""
    t.timeout = 4.0
    t.bulk_timeout = 30.0
    t.page_values = 500_000
    t._dtypes = None
    t._cov_ttl = 3.0
    t._cov_cache = {}
    t._cov_inflight = set()
    t._cov_lock = threading.Lock()
    t._reads = None
    return t


def _on_worker(fn):
    """Run fn on a worker thread (HubReadTier.coverage blocks for a fresh answer
    only off the GUI thread, as on the ReadService pool) → ('ok', res) or
    ('raised', exc)."""
    box: dict = {}

    def run():
        try:
            box["r"] = ("ok", fn())
        except Exception as exc:                       # noqa: BLE001 — handed back
            box["r"] = ("raised", exc)
    th = threading.Thread(target=run)
    th.start()
    th.join()
    return box["r"]


def _same(a, b) -> bool:
    return len(a) == len(b) and all(
        np.array_equal(np.asarray(p, "f8"), np.asarray(q, "f8"), equal_nan=True)
        for p, q in zip(a, b, strict=True))


# -- HubReadTier: the checked twins; the plain reads unchanged -----------------------

def test_hub_query_failure_reads_empty_but_query_strict_raises():
    tier = _tier(_store(0, 600))
    tier.stub.fail_query = True
    x, y = tier.query(KEY, BASE, BASE + 600, 500)       # unchanged: error → empty
    assert len(x) == 0 and len(y) == 0
    with pytest.raises(HubReadError, match="hub query"):
        tier.query_strict(KEY, BASE, BASE + 600, 500)
    tier.stub.fail_query = False
    assert _same(tier.query_strict(KEY, BASE, BASE + 600, 500),
                 tier.query(KEY, BASE, BASE + 600, 500))


def test_failed_coverage_reads_empty_but_coverage_known_raises_until_the_hub_answers():
    tier = _tier(_store(0, 600))
    tier.stub.fail_coverage = True
    kind, cov = _on_worker(lambda: tier.coverage(KEY))
    assert kind == "ok" and cov == [] and list(cov) == []   # unchanged: [] for 3 s
    kind, exc = _on_worker(lambda: tier.coverage_known(KEY))
    assert kind == "raised" and isinstance(exc, HubReadError)
    calls = tier.stub.coverage_calls
    kind, cov = _on_worker(lambda: tier.coverage(KEY))      # the cached failure is
    assert kind == "ok" and cov == [] and tier.stub.coverage_calls == calls   # served
    tier.stub.fail_coverage = False                     # the hub answers again:
    _age(tier, 0.25)                                    # the first retry, 250 ms later,
    kind, cov = _on_worker(lambda: tier.coverage_known(KEY))   # asks again
    assert kind == "ok" and cov == [(BASE, BASE + 600)]
    assert tier.stub.coverage_calls == calls + 1


def _age(tier, seconds, key=KEY):
    """Backdate the cached coverage answer of `key` by `seconds`."""
    t, cov = tier._cov_cache[key]
    tier._cov_cache[key] = (t - seconds, cov)


def test_a_fast_coverage_failure_is_asked_again_only_after_a_floor():
    """Review nit: a GetCoverage that failed FAST (a hub up but rejecting: overloaded,
    an auth error) was asked again by every display read — 144 RPCs in a 2 s drag.
    It is asked again once _FAILED_RECHECK (0.2 s, under the first chart retry's 250
    ms) has passed; meanwhile coverage_known raises at once, no RPC."""
    tier = _tier(_store(0, 600))
    tier.stub.fail_coverage = True
    assert _on_worker(lambda: tier.coverage_known(KEY))[0] == "raised"
    calls = tier.stub.coverage_calls
    for _ in range(5):
        assert _on_worker(lambda: tier.coverage_known(KEY))[0] == "raised"
    assert tier.stub.coverage_calls == calls            # no RPC within the floor
    _age(tier, 0.21)
    assert _on_worker(lambda: tier.coverage_known(KEY))[0] == "raised"
    assert tier.stub.coverage_calls == calls + 1        # asked again after it


def test_coverage_known_serves_the_last_known_answer_when_a_refresh_fails():
    tier = _tier(_store(0, 600))
    assert _on_worker(lambda: tier.coverage_known(KEY)) == ("ok", [(BASE, BASE + 600)])
    tier._cov_cache[KEY] = (time.monotonic() - 10.0, tier._cov_cache[KEY][1])  # stale
    tier.stub.fail_coverage = True
    assert _on_worker(lambda: tier.coverage_known(KEY)) == ("ok", [(BASE, BASE + 600)])
    assert _on_worker(lambda: tier.coverage(KEY)) == ("ok", [(BASE, BASE + 600)])


def test_coverage_known_on_the_gui_thread_raises_while_not_known():
    tier = _tier(_store(0, 600))
    tier.stub.fail_coverage = True
    tier._cov_inflight.add(KEY)                         # no background refresh here
    assert tier.coverage(KEY) == []                     # unchanged: [] at once
    with pytest.raises(HubReadError):
        tier.coverage_known(KEY)
    tier._cov_cache[KEY] = (time.monotonic(), [(BASE, BASE + 600)])
    assert tier.coverage_known(KEY) == [(BASE, BASE + 600)]


def test_a_hung_hub_is_asked_for_coverage_once_per_recheck(monkeypatch):
    """Review should (phase A): a GetCoverage that sat on its 4 s deadline holds one
    of the ReadService's two workers that long. While the hub's coverage is unknown,
    base, detail, their retries and the other charts all read through
    coverage_known: after such a slow failure they raise at once (no RPC) until the
    recheck is due, so a hung hub cannot starve the local chart reads."""
    from ferrodac.net import readtier
    now = [100.0]
    monkeypatch.setattr(readtier, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    tier = _tier(_store(0, 600))
    tier.stub.fail_coverage = True
    real = tier.stub.GetCoverage

    def hung(req, timeout=None):
        if tier.stub.fail_coverage:
            now[0] += 4.0                              # sat on its deadline
        return real(req, timeout)
    tier.stub.GetCoverage = hung
    for _ in range(6):
        kind, exc = _on_worker(lambda: tier.coverage_known(KEY))
        assert kind == "raised" and isinstance(exc, HubReadError)
    assert tier.stub.coverage_calls == 1
    now[0] += 0.9
    assert _on_worker(lambda: tier.coverage_known(KEY))[0] == "raised"
    assert tier.stub.coverage_calls == 1
    now[0] += 0.2                                      # the recheck is due, and the
    tier.stub.fail_coverage = False                    # hub answers again
    assert _on_worker(lambda: tier.coverage_known(KEY)) == ("ok", [(BASE, BASE + 600)])
    assert tier.stub.coverage_calls == 2
    # every other caller keeps coverage()'s contract: the failure read as [] meanwhile
    tier._cov_cache.clear()
    tier.stub.fail_coverage = True
    assert _on_worker(lambda: tier.coverage(KEY)) == ("ok", [])


def test_concurrent_display_reads_share_one_coverage_ask():
    """Review should (phase A): while one read re-asks the hub for a coverage it could
    not give, another display read of the series raises at once instead of sending
    a second GetCoverage (base and detail of one curve run in parallel)."""
    tier = _tier(_store(0, 600))
    tier.stub.fail_coverage = True
    assert _on_worker(lambda: tier.coverage_known(KEY))[0] == "raised"
    tier.stub.fail_coverage = False
    _age(tier, 0.25)                                    # a retry's time: asked again
    calls = tier.stub.coverage_calls
    real = tier.stub.GetCoverage
    entered, gate = threading.Event(), threading.Event()

    def slow(req, timeout=None):
        entered.set()
        gate.wait(5.0)
        return real(req, timeout)
    tier.stub.GetCoverage = slow
    box: dict = {}
    first = threading.Thread(target=lambda: box.__setitem__(
        "first", _on_worker(lambda: tier.coverage_known(KEY))))
    first.start()
    assert entered.wait(5.0)
    kind, exc = _on_worker(lambda: tier.coverage_known(KEY))   # while it asks
    assert kind == "raised" and isinstance(exc, HubReadError)
    gate.set()
    first.join(5.0)
    assert box["first"] == ("ok", [(BASE, BASE + 600)])
    assert tier.stub.coverage_calls == calls + 1


def test_a_hub_that_answers_no_data_is_known_empty():
    tier = _tier(_store(0, 600))
    assert _on_worker(lambda: tier.coverage_known("hub/other")) == ("ok", [])


# -- Resolver: query() unchanged, query_display() lists the failed spans ------------

def _resolver(local_span=None, hub_span=(0, 3600)):
    """A viewer: an (optional) local store over local_span and the hub over hub_span."""
    tiers = [_store(*local_span)] if local_span is not None else []
    r = Resolver(tiers)
    hub = _tier(_store(*hub_span))
    r.set_remote(hub)
    return r, hub


@pytest.mark.parametrize("fail", ["query", "coverage"])
def test_resolver_query_is_unchanged_by_a_failing_hub(fail):
    """Pin: Resolver.query (exports, analysis, procedures, the Timeline preview)
    still reads a failed hub span as no data — the local span alone, budgeted as
    before, no marker."""
    r, hub = _resolver(local_span=(0, 1200))
    setattr(hub.stub, f"fail_{fail}", True)
    kind, res = _on_worker(lambda: r.query(KEY, BASE, BASE + 3600, 1200))
    assert kind == "ok"
    local = r.tiers[0]
    if fail == "query":                                  # coverage known → partitioned
        want = local.query(KEY, BASE, BASE + 1200, max(50, int(1200 * 1200 / 3600)))
    else:                                                # coverage failed → local only
        want = local.query(KEY, BASE, BASE + 1200, 1200)
    assert _same(res, want)


def test_display_read_matches_query_when_every_tier_answers():
    r, _hub = _resolver(local_span=(0, 1200))
    for t0, t1, mp in ((0, 3600, 1200), (600, 1800, 400), (1500, 3000, 1600)):
        kind, q = _on_worker(lambda a=t0, b=t1, n=mp: r.query(KEY, BASE + a, BASE + b, n))
        kind2, d = _on_worker(lambda a=t0, b=t1, n=mp:
                              r.query_display(KEY, BASE + a, BASE + b, n))
        assert kind == kind2 == "ok"
        assert _same(q, d[:2]) and d[2] == []


def test_display_read_lists_a_failed_hub_query_span_and_serves_the_rest():
    r, hub = _resolver(local_span=(0, 1200))
    hub.stub.fail_query = True
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, BASE, BASE + 3600, 1200))
    assert kind == "ok"
    assert failed == [(BASE + 1200, BASE + 3600)]       # the hub's span: not "no data"
    assert len(x) and np.nanmax(x) <= BASE + 1200       # the local span is served


def test_a_failed_display_query_is_logged_and_counted_as_query_logs_it(caplog):
    """Merge-gate should: the display read keeps a failed hub Query as a failed span
    (retried, then labelled), so the WARNING HubReadTier.query logs never ran on the
    chart path — a recording's plot export missing a curve left nothing in the Log,
    and the field check's count of hub Query timeouts (DESIGN §22.3) read zero.
    query_strict reports it as query() does, the same rate-limited counter."""
    from ferrodac.core import errors
    r, hub = _resolver(local_span=(0, 1200))
    hub.stub.fail_query = True
    with caplog.at_level(logging.WARNING, logger="ferrodac.readtier"):
        kind, (x, y, failed) = _on_worker(
            lambda: r.query_display(KEY, BASE, BASE + 3600, 1200))
    assert kind == "ok" and failed == [(BASE + 1200, BASE + 3600)]
    assert errors.counts().get(f"hub query|{KEY}") == 1
    assert [rec.levelno for rec in caplog.records
            if rec.getMessage().startswith(f"hub query failed [{KEY}]")] == [logging.WARNING]


def _viewer(cached_span, hub_span=(0, 3600)):
    """A viewer: KEY is the hub's alone; the prefetch cache holds cached_span of it
    (what a Timeline load pulled so far). No local base tier holds KEY."""
    from ferrodac.store.prefetch import PrefetchCache
    hub_store = _store(*hub_span)
    pc = PrefetchCache()
    a, b = BASE + cached_span[0], BASE + cached_span[1]
    t, v = hub_store.read_raw(KEY, a, b)
    pc.add_scalar(KEY, t, v, a, b)
    r = Resolver([_store(0, 600, key="dev/other")])          # a local store, not KEY
    r.set_prefetch(pc)
    hub = _tier(hub_store)
    r.set_remote(hub)
    return r, hub


def test_display_read_lists_spans_an_unknown_hub_coverage_could_hold():
    """A hub-only series (the prefetch cache holds part of it) and a hub whose
    coverage is not known: every span the cache does not cover may hold hub data —
    failed, not "no data"."""
    r, hub = _viewer(cached_span=(0, 1200))
    hub.stub.fail_coverage = True
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, BASE, BASE + 3600, 1200))
    assert kind == "ok"
    assert failed == [(BASE + 1200, BASE + 3600)]
    assert len(x) and np.nanmax(x) <= BASE + 1200
    # a window the cache covers whole needs no word from the hub
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, BASE + 100,
                                                              BASE + 1100, 400))
    assert kind == "ok" and failed == [] and len(x)


@pytest.mark.parametrize("window", [(-50, 150), (200, 400), (250, 350)],
                         ids=["before-the-recording", "past-its-end", "live-edge"])
def test_a_locally_recorded_series_never_fails_on_an_unknown_hub_coverage(window):
    """Review blocker (phase A): an acquisition PC whose hub is down (or was frozen at
    start-up) records KEY locally. The hub's coverage of KEY is not known, but that
    is no failure of the windows beyond the recording, its gaps or the live edge:
    the display read partitions a locally held series as query() does."""
    r, hub = _resolver(local_span=(0, 300))
    hub.stub.fail_coverage = True
    t0, t1 = BASE + window[0], BASE + window[1]
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, t0, t1, 400))
    assert kind == "ok" and failed == []
    assert len(x)                                       # the local data is drawn
    kind, plain = _on_worker(lambda: r.query(KEY, t0, t1, 400))
    assert kind == "ok" and _same(plain, (x, y))        # and exactly as query() does


def test_a_real_gap_is_not_a_failure():
    """Every tier answered and none holds [1200, 1800]: a recording gap, drawn as a
    line break as before — not a failed span."""
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source(KEY, name=KEY)
    for a, b, ep in ((0, 1200, "e0"), (1800, 3600, "e1")):
        t = BASE + np.arange(a, b + 0.5, 1.0)
        st.append(KEY, t, np.ones_like(t), epoch=ep)
    st.finalize_rollups(KEY)
    r = Resolver([])
    hub = _tier(st)
    r.set_remote(hub)
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, BASE, BASE + 3600, 1200))
    assert kind == "ok" and failed == []
    assert np.isnan(x).any()                            # the gap marker, as query() has
    assert _same(_on_worker(lambda: r.query(KEY, BASE, BASE + 3600, 1200))[1], (x, y))


def test_a_locally_recorded_chart_shows_no_load_label_while_the_hub_is_down():
    """Review blocker (phase A), at the chart: a ChartFeed curve over a locally recorded
    series, the hub unreachable — a parked window past the recording, a zoom across
    its start, and LIVE never schedule a retry or show "loading"/"failed to load"."""
    from ferrodac.store import TimeContext
    from ferrodac.ui.chartfeed import ChartFeed
    r, hub = _resolver(local_span=(0, 300))
    hub.stub.fail_coverage = True

    class Reads:                                        # the pool: a worker, then deliver
        def query_display(self, series, t0, t1, mp, key=None, on_result=None,
                          on_error=None, bracket=False):
            kind, res = _on_worker(lambda: r.query_display(series, t0, t1, mp,
                                                           bracket=bracket))
            (on_result if kind == "ok" else on_error)(res)

    class Panel:
        def __init__(self):
            self._query_owned: set = set()
            self.plot = types.SimpleNamespace(width=lambda: 400)
            self.states: list = []
            self.drawn: dict = {}

        def curve_keys(self):
            return [KEY]

        def set_query_owned(self, keys):
            self._query_owned = set(keys)

        def set_window_curve(self, key, x, y, keep_newer=False, span=None, keep=()):
            self.drawn[key] = int(np.isfinite(np.asarray(x, "f8")).sum())

        def set_load_state(self, key, state):
            self.states.append(state)

    panel, due = Panel(), []
    tc = TimeContext(width=200.0, now_fn=lambda: BASE + 310)
    replay = types.SimpleNamespace(playback=types.SimpleNamespace(_is_trace=lambda k: False))
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: r, reads=lambda: Reads(),
                   time_context=lambda: tc, replay=lambda: replay,
                   later=lambda ms, fn: due.append(fn))
    tc.park_window(BASE + 150, BASE + 400)              # past the recording's end
    cf.reconcile(force=True)
    cf.on_chart_zoom(panel, BASE - 50, BASE + 100)      # across its start
    tc.follow_now()
    cf.reconcile(force=True)                            # LIVE: the edge past the data
    cf.on_chart_zoom(panel, BASE + 200, BASE + 310)
    assert panel.drawn[KEY] > 0
    assert due == [] and set(panel.states) <= {None}
    assert cf.draws_pending() == 0


# -- bracketed edges against today's hub (DESIGN §22 I-15) -------------------------

def test_against_todays_hub_a_bracketed_read_asks_a_little_wider_and_trims():
    """The hub's Query cannot be asked to bracket without a contract change (today's
    hub runs plain ZarrStore.query), so the display read asks for the edge segment a
    little wider — by at least two buckets, at most max(2 buckets, GAP_MIN_S), never
    past the hub's coverage — with the budget scaled to keep the density, and keeps
    one sample beyond each edge. Without
    ``bracket`` it asks exactly the window, as every other reader does."""
    r, hub = _resolver()                                # hub-only, 1 Hz over [0, 3600]
    t0, t1 = BASE + 600.5, BASE + 700.5
    kind, (x, y, failed) = _on_worker(lambda: r.query_display(KEY, t0, t1, 400,
                                                              bracket=True))
    assert kind == "ok" and failed == []
    (q0, q1, n), = hub.stub.queries
    assert t0 - 30.0 <= q0 < t0 and t1 < q1 <= t1 + 30.0 and n > 400
    fin = x[np.isfinite(x)]
    assert fin[0] == BASE + 600.0 and fin[-1] == BASE + 701.0    # one sample beyond
    hub.stub.queries.clear()
    kind, plain = _on_worker(lambda: r.query_display(KEY, t0, t1, 400))
    assert hub.stub.queries == [(t0, t1, 400)]          # unbracketed: the window
    fin = plain[0][np.isfinite(plain[0])]
    assert fin[0] == BASE + 601.0 and fin[-1] == BASE + 700.0
    hub.stub.queries.clear()
    kind, q = _on_worker(lambda: r.query(KEY, t0, t1, 400))
    assert hub.stub.queries == [(t0, t1, 400)] and _same(q, plain[:2])


def test_a_bracketed_hub_read_stays_inside_the_hubs_coverage():
    """The widening never crosses a coverage edge of the hub: a window that opens at
    the hub's first sample is asked from there."""
    r, hub = _resolver(hub_span=(100, 3600))
    kind, (x, _y, _f) = _on_worker(lambda: r.query_display(KEY, BASE + 100, BASE + 200,
                                                           400, bracket=True))
    (q0, _q1, _n), = hub.stub.queries
    assert kind == "ok" and q0 == BASE + 100
    assert x[np.isfinite(x)][0] == BASE + 100


# -- ReadService ---------------------------------------------------------------------

def test_read_service_delivers_the_display_triple_and_query_stays_a_pair():
    r, hub = _resolver(local_span=(0, 1200))
    hub.stub.fail_query = True
    svc = ReadService(r)
    got: dict = {}
    try:
        svc.query_display(KEY, BASE, BASE + 3600, 1200, key="d",
                          on_result=lambda res: got.__setitem__("d", res))
        svc.query(KEY, BASE, BASE + 3600, 1200, key="q",
                  on_result=lambda res: got.__setitem__("q", res))
        deadline = time.monotonic() + 5.0
        while len(got) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
    finally:
        svc.shutdown()
    assert len(got["d"]) == 3 and got["d"][2] == [(BASE + 1200, BASE + 3600)]
    assert len(got["q"]) == 2 and _same(got["q"], got["d"][:2])
