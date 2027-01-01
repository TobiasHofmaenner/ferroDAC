"""A slow or hung hub must never freeze the GUI (1.4.2, field report 2026-12-16).

helios answered nothing for minutes after a reboot (I/O pressure ~90 %) and the
user's app stalled 12.3 s and 49.2 s on a project switch: every hub route of the
layout ran `HubReadTier.source_dtype` → a blocking ListSources ON THE GUI THREAD,
and a failed one left the catalog unknown, so the next route waited the whole
deadline again. Here:

- the tier's catalog: never an RPC on the GUI thread, one fetch at a time, a
  failure held back by a backoff (never retried per call);
- the coverage hold: a GetCoverage that sat on its deadline makes every reader
  serve the last known at once (unknown where there is none: I-14) until the hub
  answers again;
- the real MainWindow against a real gRPC hub whose every RPC hangs until its
  deadline (tests/hanging_hub.py): a project switch with many hub routes, the
  Timeline, Sources, Events, export, curation and backup dialogs, local API reads
  and the disconnect never make an RPC on the GUI thread nor stall it on the hub;
  a waterfall restored before the catalog gets its history once the catalog lands;
- the two "Failed to disconnect" RuntimeWarnings of the same log.
"""

import json
import os
import tempfile
import threading
import time
import types
import warnings

import numpy as np
import pytest

pytest.importorskip("grpc")

from ferrodac.net import readtier  # noqa: E402
from ferrodac.net.readtier import HubReadError, HubReadTier  # noqa: E402


# -- the tier, its stub faked -------------------------------------------------------

class _Hung(Exception):
    """What a gRPC call that sat on its deadline raises (DEADLINE_EXCEEDED)."""


class _Stub:
    """ListSources / GetCoverage that hang until their timeout (``hung``) or answer;
    every call is recorded with its thread."""

    def __init__(self):
        self.hung = True
        self.calls: list = []
        self.lock = threading.Lock()
        self.sources = [("hub/a", "A", "mbar", "scalar"), ("hub/spec", "S", "", "trace")]
        self.cov = [(100.0, 200.0)]

    def _note(self, what):
        with self.lock:
            self.calls.append((what, threading.current_thread()))

    def n(self, what) -> int:
        with self.lock:
            return sum(1 for w, _t in self.calls if w == what)

    def ListSources(self, req, timeout=None):                 # noqa: N802 — gRPC API
        self._note("ListSources")
        if self.hung:
            time.sleep(timeout)
            raise _Hung("DEADLINE_EXCEEDED")
        return types.SimpleNamespace(sources=[
            types.SimpleNamespace(key=k, name=n, unit=u, dtype=d)
            for k, n, u, d in self.sources])

    def GetCoverage(self, req, timeout=None):                 # noqa: N802
        self._note("GetCoverage")
        if self.hung:
            time.sleep(timeout)
            raise _Hung("DEADLINE_EXCEEDED")
        return types.SimpleNamespace(intervals=[
            types.SimpleNamespace(t0=a, t1=b) for a, b in self.cov])


@pytest.fixture(autouse=True)
def _no_hub_threads_left():
    """The background fetches a test here starts (refresh_catalog's and the async
    coverage refresh's daemon threads on a fake hung stub, each up to its timeout)
    end before the next test, so they never run into another module's timing
    test (Windows CI: test_hub_projects' loop-stall check failed after these)."""
    yield
    deadline = time.monotonic() + 5.0
    for th in threading.enumerate():
        if th.name in ("hub-catalog", "hub-cov-refresh") and th.is_alive():
            th.join(max(0.0, deadline - time.monotonic()))


def _tier(stub, timeout=0.4):
    t = HubReadTier.__new__(HubReadTier)                      # no channel: stub faked
    t.stub, t.token, t.timeout = stub, "", timeout
    t.bulk_timeout, t.page_values, t._dtypes = 30.0, 500_000, None
    t._cov_ttl, t._cov_cache, t._cov_inflight = 3.0, {}, set()
    t._cov_lock, t._reads = threading.Lock(), None
    return t


def _on_worker(fn):
    box: dict = {}

    def run():
        t0 = time.monotonic()
        try:
            box["r"] = ("ok", fn())
        except Exception as exc:                              # noqa: BLE001
            box["r"] = ("raised", exc)
        box["s"] = time.monotonic() - t0
    th = threading.Thread(target=run)
    th.start()
    th.join(10.0)
    return box["r"], box["s"]


def _until(cond, secs=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_source_dtype_never_calls_the_hub_on_the_gui_thread():
    """The field stall: on the GUI thread source_dtype answers from the cache AT
    ONCE ("scalar" while the catalog is not in) and asks for ONE background fetch,
    however many routes ask; the catalog then answers every key."""
    stub = _Stub()
    t = _tier(stub)
    t0 = time.monotonic()
    for _ in range(12):                                       # twelve hub routes
        assert t.source_dtype("hub/spec") == "scalar"
    assert time.monotonic() - t0 < 0.1, "source_dtype waited on the hub"
    assert t.dtype_pending("hub/spec")                        # a placeholder answer
    assert _until(lambda: stub.n("ListSources") == 1)
    assert all(th is not threading.main_thread() for _w, th in stub.calls)
    time.sleep(0.6)                                           # the fetch fails…
    assert stub.n("ListSources") == 1                         # …and is not asked per call
    for _ in range(12):
        assert t.source_dtype("hub/spec") == "scalar"
    assert stub.n("ListSources") == 1


def test_a_failed_catalog_fetch_is_held_back_by_its_backoff(monkeypatch):
    """A worker waits for the FIRST catalog (accuracy), but a failure is cached: no
    caller on any thread asks again before the backoff ran out; then one fetch
    serves all, and a key it lists is no longer pending."""
    monkeypatch.setattr(readtier, "_CATALOG_BACKOFF", 0.8, raising=False)
    stub = _Stub()
    t = _tier(stub, timeout=0.3)
    (kind, dt), secs = _on_worker(lambda: t.source_dtype("hub/spec"))
    assert (kind, dt) == ("ok", "scalar") and secs >= 0.25     # waited the one fetch
    for _ in range(10):                                        # inside the backoff
        (_k, dt), secs = _on_worker(lambda: t.source_dtype("hub/spec"))
        assert dt == "scalar" and secs < 0.1
        assert t.source_dtype("hub/a") == "scalar"             # the GUI thread too
    assert stub.n("ListSources") == 1
    stub.hung = False
    assert _until(lambda: time.monotonic() >= t._cat_retry_at)   # the backoff ran out
    (_k, dt), _s = _on_worker(lambda: t.source_dtype("hub/spec"))
    assert dt == "trace" and stub.n("ListSources") == 2
    assert not t.dtype_pending("hub/spec")
    assert t.source_dtype("hub/a") == "scalar" and not t.dtype_pending("hub/a")


def test_the_catalog_settles_a_key_it_does_not_list():
    """A key the hub does not list (a local-only source) asks for one more fetch;
    once a good fetch was asked for it and did not list it, it is no longer
    pending and asks no more."""
    stub = _Stub()
    stub.hung = False
    t = _tier(stub)
    assert t.refresh_catalog()
    assert _until(lambda: t._dtypes is not None)
    assert t.dtype_pending("local/only")                       # not looked up yet
    t._cat_ok_at -= readtier._CATALOG_MISS + 1                 # the miss interval ran out
    assert t.source_dtype("local/only") == "scalar"
    assert _until(lambda: stub.n("ListSources") == 2 and t._cat_busy is None)
    assert not t.dtype_pending("local/only")
    t._cat_ok_at -= readtier._CATALOG_MISS + 1
    assert t.source_dtype("local/only") == "scalar"
    time.sleep(0.1)
    assert stub.n("ListSources") == 2                          # settled: not asked again


def test_coverage_on_a_hung_hub_is_served_at_once_and_recovers(monkeypatch):
    """§22.3's follow-up: once a GetCoverage sat on its deadline, every reader is
    served at once for the hold (no RPC): the last known answer, or an unknown one
    (coverage_known raises: I-14). The first reader after the hold asks again (one
    probe); the hub's answer ends the hold."""
    monkeypatch.setattr(readtier, "_SLOW_HOLD", 0.6, raising=False)
    stub = _Stub()
    t = _tier(stub, timeout=0.4)
    t._cov_cache["hub/b"] = (time.monotonic() - 10.0, [(1.0, 2.0)])   # known, stale
    (kind, cov), secs = _on_worker(lambda: t.coverage("hub/a"))
    assert kind == "ok" and cov == [] and secs >= 0.35        # the one deadline
    n = stub.n("GetCoverage")
    for key in ("hub/c", "hub/d", "hub/e", "hub/a"):
        (kind, cov), secs = _on_worker(lambda key=key: t.coverage(key))
        assert (kind, cov) == ("ok", []) and secs < 0.1, (key, secs)
        (kind, exc), secs = _on_worker(lambda key=key: t.coverage_known(key))
        assert kind == "raised" and isinstance(exc, HubReadError) and secs < 0.1
    (kind, cov), secs = _on_worker(lambda: t.coverage("hub/b"))
    assert cov == [(1.0, 2.0)] and secs < 0.1                  # the last known
    assert t.coverage("hub/f") == []                           # GUI thread: no refresh
    time.sleep(0.05)
    assert stub.n("GetCoverage") == n                          # nothing asked meanwhile
    stub.hung = False                                          # the hub answers again
    time.sleep(0.65)                                           # the hold ran out
    (kind, cov), secs = _on_worker(lambda: t.coverage_known("hub/c"))
    assert (kind, cov) == ("ok", [(100.0, 200.0)])             # the probe: fresh
    (kind, cov), secs = _on_worker(lambda: t.coverage("hub/d"))
    assert cov == [(100.0, 200.0)]                             # recovered: asked as usual
    assert stub.n("GetCoverage") == n + 2


def test_a_good_catalog_ends_the_coverage_hold():
    """The catalog's answer proves the hub answers: the hold ends and the failures
    cached meanwhile are asked again by the next read."""
    stub = _Stub()
    t = _tier(stub, timeout=0.3)
    _on_worker(lambda: t.coverage("hub/spec"))                 # sat on its deadline
    assert getattr(t, "_slow_hold", 0)
    stub.hung = False
    t._cat_retry_at = 0.0
    (kind, _srcs), _s = _on_worker(t.sources)
    assert kind == "ok" and not t._slow_hold
    (kind, cov), _s = _on_worker(lambda: t.coverage("hub/spec"))
    assert cov == [(100.0, 200.0)]


# -- a placeholder dtype is never acted on (the merge-gate fixes) -------------------

_SCANS = np.linspace(100.0, 200.0, 11)


class _ReadStub(_Stub):
    """The hub's reads too: ListSources hangs (``list_hung``) on its own, the way an
    overloaded hub times out its heaviest metadata call while it still answers
    coverage and reads. ReadRaw of a trace series answers nothing (the hub reads
    scalar epochs only); ReadRawTrace answers its scans."""

    def __init__(self):
        super().__init__()
        self.hung = False
        self.list_hung = True

    def ListSources(self, req, timeout=None):                 # noqa: N802 — gRPC API
        if self.list_hung:
            self._note("ListSources")
            time.sleep(timeout)
            raise _Hung("DEADLINE_EXCEEDED")
        return super().ListSources(req, timeout)              # (noted there)

    def ReadRaw(self, req, timeout=None):                     # noqa: N802
        from ferrodac_contract.v1 import data_plane_pb2 as pb
        self._note("ReadRaw")
        return pb.RawScalar(t=[], v=[], total_values=0)

    def ReadRawTrace(self, req, timeout=None):                # noqa: N802
        from ferrodac_contract.v1 import data_plane_pb2 as pb
        self._note("ReadRawTrace")
        y = np.ones((len(_SCANS), 4))
        return pb.RawTrace(blocks=[pb.TraceBlock(
            t=_SCANS.tolist(), y=y.ravel().tolist(), x=[1.0, 2.0, 3.0, 4.0], m=4,
            epoch="e1")], total_values=int(y.size))


def _prefetcher(t, store=None):
    from ferrodac.store.prefetch import PrefetchCache
    from ferrodac.store.prefetcher import PlaybackPrefetcher
    from ferrodac.store.resolver import Resolver
    cache = PrefetchCache()
    res = Resolver([])
    res.set_prefetch(cache)
    res.set_remote(t)
    pf = PlaybackPrefetcher(resolver=res, hub=t, cache=cache,
                            tc=types.SimpleNamespace(nav=0), chunk_s=1000.0,
                            sources_fn=lambda: ["hub/spec"], store=store)
    return pf, cache, res


def test_the_prefetcher_never_fills_a_source_the_hub_has_not_named():
    """The hub answers coverage and reads but not ListSources (an overloaded hub's
    heaviest call): the hub-only spectrum's dtype is a placeholder. Read as a
    "scalar", its ReadRaw answered nothing and the RAM cache marked the span
    filled, so the waterfall read 0 scans there for good, also once the catalog
    said "trace". It is left for a later pass now and filled right after."""
    stub = _ReadStub()
    t = _tier(stub, timeout=0.2)
    pf, cache, res = _prefetcher(t)

    def fill():
        cov = t.coverage("hub/spec")
        return pf._fill("hub/spec", cov, 200.0, [(100.0, 200.0)], 0, None)
    _on_worker(fill)
    assert cache.coverage("hub/spec") == []                    # nothing marked
    assert stub.n("ReadRaw") == 0                              # not read on a guess
    stub.list_hung = False                                     # the catalog arrives
    t._cat_retry_at = 0.0
    _on_worker(t.sources)
    assert t.source_dtype("hub/spec") == "trace"
    (kind, did), _s = _on_worker(fill)
    assert (kind, did) == ("ok", True)
    (kind, blocks), _s = _on_worker(lambda: res.query_trace("hub/spec", 100.0, 200.0))
    assert kind == "ok" and sum(len(b[0]) for b in blocks) == len(_SCANS)


def test_the_hub_answering_again_asks_for_the_catalog_at_once(monkeypatch):
    """A failed catalog waits out its backoff (up to a minute), but the first answer
    the hub gives afterwards (a coverage read) asks for it at once, ONCE per failure
    streak: a hub that answers coverage but still not ListSources is not asked per
    answer."""
    monkeypatch.setattr(readtier, "_CATALOG_BACKOFF", 60.0, raising=False)
    stub = _ReadStub()
    t = _tier(stub, timeout=0.2)
    t._cov_ttl = 0.0                                           # every read asks
    assert t.refresh_catalog()                                 # at connect: hung
    assert _until(lambda: t._cat_busy is None and stub.n("ListSources") == 1)
    assert t._dtypes is None and t._cat_retry_at > time.monotonic() + 30
    stub.list_hung = False                                     # the hub recovers
    _on_worker(lambda: t.coverage("hub/a"))                    # answered
    assert _until(lambda: t._dtypes is not None), "the catalog waited out its backoff"
    assert stub.n("ListSources") == 2
    assert t.source_dtype("hub/spec") == "trace"
    # a new failure streak on a hub that answers coverage but not ListSources
    stub.list_hung = True
    t._cat_ok_at -= readtier._CATALOG_REFRESH + 1
    assert t.refresh_catalog()
    assert _until(lambda: t._cat_busy is None and stub.n("ListSources") == 3)
    for _ in range(4):
        _on_worker(lambda: t.coverage("hub/a"))
    assert _until(lambda: t._cat_busy is None and stub.n("ListSources") == 4)
    time.sleep(0.3)
    for _ in range(4):
        _on_worker(lambda: t.coverage("hub/a"))
    time.sleep(0.3)
    assert stub.n("ListSources") == 4                          # one early retry only
    assert t.source_dtype("hub/spec") == "trace"               # known stays known


def test_a_pin_never_records_a_guessed_dtype(tmp_path):
    """The pin writes a source's dtype into the durable store once and for good. A
    hub-only spectrum the hub has not named was recorded as a plain value (no
    waterfall offline, a value port). The pin asks the catalog once itself (past
    its backoff); what it still does not name is left out and reported."""
    from ferrodac.store.zarrstore import ZarrStore
    stub = _ReadStub()
    t = _tier(stub, timeout=0.2)
    store = ZarrStore(str(tmp_path / "store.zarr"))
    pf, _cache, _res = _prefetcher(t, store)
    (kind, n), _s = _on_worker(lambda: pf.pin_sync(100.0, 200.0))
    assert (kind, n) == ("ok", 0)
    assert "hub/spec" not in store.sources()                   # no guessed group
    assert getattr(pf, "pin_skipped", None) == ["hub/spec"]
    calls = stub.n("ListSources")
    stub.list_hung = False                                     # the hub lists it now,
    assert t._cat_retry_at > time.monotonic()                  # inside the backoff
    (kind, n), _s = _on_worker(lambda: pf.pin_sync(100.0, 200.0))
    assert (kind, n) == ("ok", 1) and stub.n("ListSources") == calls + 1
    assert store.source_dtype("hub/spec") == "trace"
    assert pf.pin_skipped == []
    assert sum(len(b[0]) for b in store.read_raw_trace("hub/spec", 100.0, 200.0)) \
        == len(_SCANS)


def test_the_timer_refresh_asks_for_a_missed_key_after_the_miss_interval():
    """A waterfall's route looks its key up ONCE: a key the catalog does not list
    must be asked for by the controller's timer after the miss interval (15 s),
    not after the full refresh interval."""
    stub = _Stub()
    stub.hung = False
    t = _tier(stub)
    assert t.refresh_catalog()
    assert _until(lambda: t._cat_busy is None and t._dtypes is not None)
    assert t.source_dtype("hub/new_spec") == "scalar"          # not listed: missed
    time.sleep(0.05)
    assert stub.n("ListSources") == 1                          # too soon after the last
    t._cat_ok_at -= readtier._CATALOG_MISS + 1                 # 15 s later, the timer:
    assert t.refresh_catalog()
    assert _until(lambda: stub.n("ListSources") == 2)


def test_keys_looked_up_during_the_first_fetch_ask_no_second_one():
    """A layout restored at connect looks every route's key up while the first
    ListSources is in flight; the answer lists them, so the timer's miss refresh
    must not ask again 15 s later."""
    stub = _Stub()
    stub.hung = False
    gate = threading.Event()
    real = stub.ListSources

    def slow(req, timeout=None):
        gate.wait(5.0)
        return real(req, timeout)
    stub.ListSources = slow
    t = _tier(stub)
    assert t.refresh_catalog()
    assert t.source_dtype("hub/spec") == "scalar"              # in flight: placeholder
    gate.set()
    assert _until(lambda: t._cat_busy is None and t._dtypes is not None)
    assert t.source_dtype("hub/spec") == "trace"
    t._cat_ok_at -= readtier._CATALOG_MISS + 1                 # 15 s later, the timer:
    assert not t.refresh_catalog()
    assert stub.n("ListSources") == 1


def test_a_short_catalog_answer_keeps_the_known_dtypes():
    """A source's dtype never changes on the hub. A short answer (a restarted hub
    whose store listing failed) turned a known trace back into a "scalar"."""
    stub = _Stub()
    stub.hung = False
    t = _tier(stub)
    _on_worker(t.sources)
    assert t.source_dtype("hub/spec") == "trace"
    stub.sources = []
    _on_worker(t.sources)
    assert t.source_dtype("hub/spec") == "trace" and not t.dtype_pending("hub/spec")


# -- the real MainWindow against a hung hub ----------------------------------------

_N = 12                                                       # hub routes in the layout


def _layout():
    panels = [{"id": "c1", "kind": "chart", "title": "Pressures"},
              {"id": "c2", "kind": "chart", "title": "Temperatures"},
              {"id": "wf", "kind": "waterfall", "title": "RGA"},
              {"id": "nv", "kind": "numeric", "title": "Gauge"}]
    routes = {f"hubdev/ch{i}": ["c1" if i % 2 else "c2"] for i in range(_N)}
    routes["hubdev/spec"] = ["wf"]
    routes["hubdev/ch0"].append("nv")
    return {"panels": panels, "routes": routes}


def _hub_project(w, name="On the hub"):
    p = w._project_mgr.track(tempfile.mkdtemp(), name)
    os.makedirs(os.path.dirname(p.working_path), exist_ok=True)
    with open(p.working_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "devices": [], "dock": {}, "layout": _layout()}, fh)
    return p


def _pump(qapp, secs, until=None):
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        qapp.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.005)
    return until() if until is not None else True


def _short_deadlines(w):
    """The hung hub's deadlines, shortened so the test is quick (each blocking RPC
    on the GUI thread would still stall it far over the 250 ms bound)."""
    if w.hub.read_tier is not None:
        w.hub.read_tier.timeout = 0.6
    if w.hub.backup is not None:
        w.hub.backup.timeout = 0.6


@pytest.mark.ui
def test_the_stall_probe_tells_a_wait_from_work(qapp):
    """The GUI-stall assertion's classifier: a lock held by a worker, an event wait
    and a sleep are waits; a busy loop is work."""
    from hanging_hub import StallProbe
    probe = StallProbe(0.1)
    lock = threading.Lock()

    def busy():
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.3:
            sum(range(200))

    def locked():
        held = threading.Event()

        def hold():
            with lock:
                held.set()
                time.sleep(0.3)
        threading.Thread(target=hold).start()
        held.wait(1.0)
        with lock:
            pass
    try:
        probe.arm()
        for fn in (busy, lambda: threading.Event().wait(0.3), locked,
                   lambda: time.sleep(0.3)):
            _pump(qapp, 0.15)
            fn()
            _pump(qapp, 0.15)
    finally:
        probe.disarm()
        probe.close()
    assert [s.waited for s in probe.stalls] == [False, True, True, True], \
        probe.report()


@pytest.fixture
def hung_hub(monkeypatch):
    from hanging_hub import GuiRpcRecorder, HangingHub
    hub = HangingHub().start()
    rec = GuiRpcRecorder().install(monkeypatch)
    yield hub, rec
    hub.stop()


@pytest.mark.ui
def test_a_hung_hub_never_blocks_the_gui(qapp, make_window, hung_hub, monkeypatch):
    """The field stall, and every other GUI path the audit drove: no RPC on the GUI
    thread, and no stall over 250 ms waiting on the hub."""
    from hanging_hub import StallProbe
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QDialog, QFileDialog
    hub, rec = hung_hub
    w = make_window()
    probe = StallProbe(0.25)
    done = []
    try:
        p = _hub_project(w)
        _pump(qapp, 0.3)
        probe.arm()
        w.hub.connect_to_hub(hub.addr, True, True)
        _short_deadlines(w)
        _pump(qapp, 0.3)

        t0 = time.monotonic()
        w._switch_project(p.id)                    # 13 hub routes: the 49 s stall
        switched = time.monotonic() - t0
        done.append("switch")
        assert w._project_mgr.active.id == p.id
        assert set(w.dashboard.routed("hubdev/ch3")) == {"c1"}
        _pump(qapp, 1.0)

        now = time.time()
        w.time_context.park_window(now - 900, now - 300)            # the charts read
        _pump(qapp, 0.5)
        w.chart_feed.on_chart_zoom(w.dashboard.panel("c1"), now - 700, now - 600)
        _pump(qapp, 0.5)
        done.append("park+zoom")

        w._open_timeline()
        tl = w._timeline_win
        for i in range(min(3, tl._src_list.count())):              # chart tracks:
            tl._src_list.item(i).setCheckState(Qt.CheckState.Checked)  # source_dtype
        _pump(qapp, 0.5)
        done.append("timeline")

        w.dashboard.refresh_ports()                                  # Sources dock
        w.sources_dock.raise_()
        w.events_dock.raise_()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                            staticmethod(lambda *a, **k: tempfile.mkdtemp()))
        w._on_export()                                               # File ▸ Export
        monkeypatch.setattr(QDialog, "exec", lambda self: 0)
        w._curate_sources()                                          # curation dialog
        w._set_hub_backup_folder()                                   # backup folders
        _pump(qapp, 0.8)
        done.append("dialogs")

        from ferrodac.ui.appcontrol import build_control_surface
        real = w._gui_bridge
        w._gui_bridge = types.SimpleNamespace(post_and_wait=lambda fn, **kw: fn())
        surface = build_control_surface(w)
        w._gui_bridge = real
        for verb, params in [("source.list", {}), ("source.read", {}),
                             ("hub.status", {}), ("layout.routes", {}),
                             ("layout.route", {"source_key": "hubdev/ch5",
                                               "sink_key": "c1"}),
                             ("time.park_window", {"t0": now - 1200, "t1": now - 600}),
                             ("time.play", {}), ("time.pause", {}),
                             ("time.go_live", {})]:
            surface.dispatch(verb, params)
            _pump(qapp, 0.1)
        done.append("local API")
        _pump(qapp, 0.5)

        t0 = time.monotonic()
        w.hub.disconnect()                                           # the 2 s join
        dropped = time.monotonic() - t0
        done.append("disconnect")
        _pump(qapp, 0.2)
    finally:
        probe.disarm()
        probe.close()

    on_gui = sorted({m for m, _s in rec.on_gui})
    assert not on_gui, (f"RPCs on the GUI thread (after {done}): {on_gui}\n"
                        + rec.on_gui[0][1])
    # no stall over 250 ms that a wait of the GUI thread made that long (a lock, an event,
    # a sleep, a join: a hub wait need not show hub frames, e.g. a lock held by a
    # worker inside an RPC) or sat in hub code; one that only computed (building
    # the layout's charts on a loaded machine) is not the hub's, and none comes near
    # a hub deadline
    assert not probe.waits(), f"after {done}:\n{probe.report(probe.waits())}"
    assert probe.worst() < 1.0, f"after {done}:\n{probe.report()}"
    # (the switch computes for up to 0.55 s on a busy machine; it was 49 s)
    assert switched < 1.0 and dropped < 0.25, (switched, dropped)
    assert sum(rec.off_gui.values()) > 0                             # the hub WAS asked


@pytest.mark.ui
def test_a_waterfall_on_a_hub_trace_backfills_once_the_catalog_arrives(
        qapp, make_window, hung_hub, monkeypatch):
    """The layout is restored while the hub does not answer ListSources: the
    waterfall's hub-only source has no port yet, so its route cannot bind, and
    the backfill takes the scalar path (nothing to draw). When the catalog lands,
    the port appears, the route binds and is backfilled as the TRACE the catalog
    names: the waterfall gets the hub's scans (it stayed empty for good before)."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    monkeypatch.setattr(readtier, "_CATALOG_BACKOFF", 0.3, raising=False)
    hub, rec = hung_hub
    w = make_window()
    try:
        p = _hub_project(w)
        w.time_context.set_grow(False)                         # a 10 min live window
        w.time_context.set_width(600.0)
        timer = getattr(w.hub, "_catalog_timer", None)          # the refresh check
        if timer is not None:
            timer.setInterval(100)
        w.hub.connect_to_hub(hub.addr, False, False)
        _short_deadlines(w)
        w._switch_project(p.id)
        wf = w.dashboard.panel("wf")
        assert wf is not None and wf._src_key is None          # no port to bind yet
        _pump(qapp, 1.0)
        assert wf._scans == []

        t1 = w.time_context.window[1]
        ts = np.linspace(t1 - 500.0, t1 - 10.0, 20)            # inside the window
        x = np.linspace(1.0, 50.0, 8)
        y = np.outer(np.arange(1, 21), np.ones(8)) * 1e-9
        hub.answer("Store/ListSources", lambda req: pb.Sources(sources=[
            pb.SourceInfo(key="hubdev/spec", name="RGA", unit="A", dtype="trace")] + [
            pb.SourceInfo(key=f"hubdev/ch{i}", name=f"ch{i}", unit="mbar",
                          dtype="scalar") for i in range(_N)]))
        hub.answer("Store/GetCoverage", lambda req: pb.Coverage(intervals=[
            pb.Interval(t0=float(ts[0]), t1=float(ts[-1]))]))
        hub.answer("Store/ReadRawTrace", lambda req: pb.RawTrace(
            blocks=[pb.TraceBlock(t=ts.tolist(), y=y.ravel().tolist(), x=x.tolist(),
                                  m=len(x), epoch="e1")],
            total_values=int(y.size)))
        hub.answer("Store/Query", lambda req: pb.Series(x=[], y=[]))
        assert _pump(qapp, 8.0, lambda: len(wf._scans) >= 10), (
            f"no scans: {len(wf._scans)}; hub calls {dict(hub.calls)}")
        assert wf._src_key == "hubdev/spec"
        assert len(wf._scans) == len(ts)                       # backfilled ONCE
        assert w.hub.read_tier.source_dtype("hubdev/spec") == "trace"
        assert not getattr(w.chart_feed, "_dtype_wait", {}).get("hubdev/spec")
        c1 = w.dashboard.panel("c1")
        assert "hubdev/ch1" in c1.curve_keys()                 # the charts bound too
        assert not rec.on_gui, sorted({m for m, _s in rec.on_gui})
    finally:
        w.hub.disconnect()


class _Reads:
    """ReadService stand-in: records each request, runs nothing."""

    def __init__(self):
        self.asked = []

    def query_trace(self, series, t0, t1, max_scans=400, *, key=None, on_result=None,
                    on_error=None):
        self.asked.append(("trace", series))

    def query_display(self, series, t0, t1, max_points=2000, *, key=None,
                      on_result=None, on_error=None, bracket=False):
        self.asked.append(("display", series))

    def query(self, series, t0, t1, max_points=2000, *, key=None, on_result=None,
              on_error=None):
        self.asked.append(("value", series))


class _Playback:
    def __init__(self):
        self.trace: set = set()
        self.pending: set = set()

    def _is_trace(self, key):
        return key in self.trace

    def dtype_pending(self, key):
        return key in self.pending


class _Wf:
    """A feed-only trace display (a waterfall): no set_window_curve."""

    def __init__(self, pid):
        self.panel_id = pid

    def feed(self, batch):
        pass


def _feed(panels, playback, routes, port_dtypes=None, replay=None):
    from ferrodac.store.replay import TimeContext
    from ferrodac.ui.chartfeed import ChartFeed
    reads = _Reads()
    tc = TimeContext(width=100.0, now_fn=lambda: 1e6)
    cf = ChartFeed(panels=lambda: panels, resolver=lambda: object(),
                   reads=lambda: reads, time_context=lambda: tc,
                   replay=replay or (lambda: types.SimpleNamespace(playback=playback)),
                   port_dtype=lambda k: (port_dtypes or {}).get(k),
                   routed=lambda k: routes.get(k, ()))
    return cf, reads


def test_a_catalog_landing_without_a_replay_keeps_the_routes_waiting():
    """recheck_dtypes forgot every waiting route when the replay was not there at
    that moment; they wait for the next catalog now."""
    wf = _Wf("wf")
    pb_ = _Playback()
    pb_.pending = {"hub/spec"}
    box = {"replay": types.SimpleNamespace(playback=pb_)}
    cf, reads = _feed([wf], pb_, {"hub/spec": {"wf"}}, replay=lambda: box["replay"])
    cf.backfill_route("hub/spec", wf)
    box["replay"] = None
    cf.recheck_dtypes()
    box["replay"] = types.SimpleNamespace(playback=pb_)
    pb_.trace, pb_.pending = {"hub/spec"}, set()
    reads.asked.clear()
    cf.recheck_dtypes()
    assert reads.asked == [("trace", "hub/spec")]


def test_a_route_backfilled_before_the_catalog_is_redone_as_a_trace():
    """The source's port was there (bound) but the hub had not named its dtype: the
    backfill took the scalar path and was remembered; the catalog calls it a trace
    → the trace backfill runs, once; a key it settled as a scalar is forgotten; a
    route removed meanwhile is not backfilled."""
    wf, gone, val = _Wf("wf"), _Wf("wf2"), _Wf("nv")
    pb_ = _Playback()
    pb_.pending = {"hub/spec", "hub/spec2", "hub/p"}
    routes = {"hub/spec": {"wf"}, "hub/spec2": {"wf2"}, "hub/p": {"nv"}}
    cf, reads = _feed([wf, gone, val], pb_, routes)
    cf.backfill_route("hub/spec", wf)
    cf.backfill_route("hub/spec2", gone)
    cf.backfill_route("hub/p", val)
    assert reads.asked == [("value", "hub/spec"), ("value", "hub/spec2"),
                           ("value", "hub/p")]
    routes["hub/spec2"] = set()                     # unrouted before the catalog
    pb_.trace = {"hub/spec", "hub/spec2"}           # the catalog landed
    pb_.pending = set()
    reads.asked.clear()
    cf.recheck_dtypes()
    assert reads.asked == [("trace", "hub/spec")]
    reads.asked.clear()
    cf.recheck_dtypes()                             # nothing left to redo
    assert reads.asked == [] and cf._dtype_wait == {}


def test_the_port_dtype_picks_the_trace_path_while_the_hub_has_not_named_it():
    """A live device's descriptor (the source port) says trace: the waterfall
    backfills as a trace at once, nothing waits for the catalog."""
    wf = _Wf("wf")
    pb_ = _Playback()
    pb_.pending = {"hub/spec"}
    cf, reads = _feed([wf], pb_, {"hub/spec": {"wf"}}, {"hub/spec": "trace"})
    cf.backfill_route("hub/spec", wf)
    assert reads.asked == [("trace", "hub/spec")] and not cf._dtype_wait


@pytest.mark.ui
def test_a_reordered_catalog_is_no_change(qapp, make_window, monkeypatch):
    """The hub lists its sources in a different order on almost every call (zarr's
    group listing): each periodic refresh rebuilt every port (Sources, Sinks,
    procedures, a layout autosave) and replaced the status line. Only a real change
    does now."""
    import random
    w = make_window()
    tier = types.SimpleNamespace(has_catalog=lambda: True)
    try:
        monkeypatch.setattr(w.hub, "_read_tier", tier)
        w.hub._hub_sources_loading = True
        srcs = [(f"hubdev/ch{i}", f"ch{i}", "mbar", "scalar") for i in range(40)]
        rebuilt, said = [], []
        monkeypatch.setattr(w.dashboard, "refresh_ports", lambda: rebuilt.append(1))
        w.hub.status.connect(said.append)
        w.hub._on_sources_gui(tier, list(srcs))
        assert len(rebuilt) == 1 and len(said) == 1
        rng = random.Random(7)
        for _ in range(6):
            shuffled = list(srcs)
            rng.shuffle(shuffled)
            w.hub._on_sources_gui(tier, shuffled)
        assert len(rebuilt) == 1 and len(said) == 1, said
        w.hub._on_sources_gui(tier, srcs + [("hubdev/new", "new", "K", "scalar")])
        assert len(rebuilt) == 2 and said[-1] == "ferroDAC Cloud: 41 hub sources loaded"
        w.hub.status.disconnect(said.append)
    finally:
        w.close()


@pytest.mark.ui
def test_the_sources_panel_says_it_waits_for_the_hub(qapp, make_window, hung_hub,
                                                     monkeypatch):
    """On a hung hub the layout's hub channels have no port: the Sources panel said
    "No sources yet. Add a device", as if the project had none. It says it waits for
    the hub's list now, and the channels replace that once the hub answers."""
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    from qtpy.QtWidgets import QLabel
    monkeypatch.setattr(readtier, "_CATALOG_BACKOFF", 0.3, raising=False)
    hub, _rec = hung_hub
    w = make_window()

    def text():
        return " ".join(lb.text() for lb in w.sources_panel.findChildren(QLabel)
                        if lb.isVisibleTo(w.sources_panel))
    try:
        p = _hub_project(w)
        w.hub.connect_to_hub(hub.addr, False, False)
        _short_deadlines(w)
        w._switch_project(p.id)
        if w.dashboard.source_ports():
            pytest.skip("this window has local sources: no empty state to read")
        assert _pump(qapp, 3.0, lambda: "Waiting for the hub" in text()), text()
        assert f"the {_N + 1} this layout routes" in text()
        timer = getattr(w.hub, "_catalog_timer", None)
        if timer is not None:
            timer.setInterval(100)
        hub.answer("Store/ListSources", lambda req: pb.Sources(sources=[
            pb.SourceInfo(key=f"hubdev/ch{i}", name=f"ch{i}", unit="mbar",
                          dtype="scalar") for i in range(_N)]))
        assert _pump(qapp, 8.0, lambda: "Waiting for the hub" not in text()), text()
    finally:
        w.hub.disconnect()
        w.close()


@pytest.mark.ui
def test_a_timeline_track_is_redrawn_as_a_spectrum_once_the_catalog_names_it(
        qapp, make_window, monkeypatch):
    """A hub-only spectrum ticked in the Timeline before the catalog landed got a
    line track and kept it. The catalog's arrival rebuilds it in place as a
    spectrogram; a source port that says trace picks the spectrogram at once."""
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QListWidgetItem
    w = make_window()
    try:
        w._open_timeline()
        tl = w._timeline_win
        dts = {"hubdev/spec": "scalar"}
        monkeypatch.setattr(w.resolver, "source_dtype", lambda k: dts.get(k, "scalar"))

        def tick(key):
            it = QListWidgetItem(key)
            it.setData(Qt.ItemDataRole.UserRole, key)
            it.setCheckState(Qt.CheckState.Checked)
            tl._toggle(it)
        tick("hubdev/spec")
        tick("hubdev/ch1")
        spec = tl._charts["hubdev/spec"]
        assert not hasattr(spec, "_img")                       # a placeholder line
        index = tl._charts_box.indexOf(spec)
        dts["hubdev/spec"] = "trace"                           # the catalog landed
        w.hub.catalog_changed.emit()
        qapp.processEvents()
        spec2 = tl._charts["hubdev/spec"]
        assert spec2 is not spec and hasattr(spec2, "_img")
        assert tl._charts_box.indexOf(spec2) == index          # in place
        assert not hasattr(tl._charts["hubdev/ch1"], "_img")
        port = types.SimpleNamespace(dtype="trace")
        real = w.dashboard.source_port
        monkeypatch.setattr(w.dashboard, "source_port",
                            lambda k: port if k == "dev/rga" else real(k))
        tick("dev/rga")                                        # a live RGA's port
        assert hasattr(tl._charts["dev/rga"], "_img")
    finally:
        w.close()


# -- the two "Failed to disconnect" RuntimeWarnings of the same log -----------------

def _runtime_warnings(rec) -> list:
    return [str(r.message) for r in rec
            if issubclass(r.category, RuntimeWarning) and "disconnect" in str(r.message)]


@pytest.mark.ui
def test_closing_the_timeline_twice_unsubscribes_once(qapp, make_window):
    """timeline.py: 'Failed to disconnect (_sync_media_marks) from signal changed()'
    — a second closeEvent disconnected the markers again."""
    from qtpy.QtGui import QCloseEvent
    w = make_window()
    try:
        w._open_timeline()
        tl = w._timeline_win
        with warnings.catch_warnings(record=True) as rec:
            warnings.simplefilter("always")
            tl.close()
            tl.closeEvent(QCloseEvent())                 # the app's own close at quit
        assert _runtime_warnings(rec) == []
    finally:
        w.close()


@pytest.mark.ui
def test_hub_disconnect_unwires_only_what_connect_wired(qapp, make_window, hung_hub):
    """hubclient: a disconnect before any agent connect warned 'Failed to disconnect
    (_on_active_changed)'; and available_changed was never unwired, so each
    reconnect left one more advertise per event behind."""
    hub, _rec = hung_hub
    w = make_window()
    try:
        calls = []
        w.hub._advertise_devices = lambda: calls.append(1)
        with warnings.catch_warnings(record=True) as rec:
            warnings.simplefilter("always")
            w.hub.disconnect()                           # never connected
            for _ in range(3):
                w.hub.connect_to_hub(hub.addr, True, False)
                w.hub.disconnect()
        assert _runtime_warnings(rec) == []
        calls.clear()
        w.hub.manager.available_changed.emit()
        w.hub.manager.active_changed.emit()
        qapp.processEvents()
        assert calls == []                               # nothing left wired
    finally:
        w.close()


@pytest.mark.ui
def test_a_route_binds_when_its_historic_port_appears(qapp, make_window):
    """A layout restored before the hub's catalog (or the store's source info)
    listed a routed source left that route unbound for good: the port appeared
    later, but no display ever added the source. It binds and backfills now."""
    w = make_window()
    try:
        w.dashboard.import_layout({
            "panels": [{"id": "c1", "kind": "chart", "title": "C"},
                       {"id": "wf", "kind": "waterfall", "title": "W"}],
            "routes": {"hubdev/ch1": ["c1"], "hubdev/spec": ["wf"]}})
        c1, wf = w.dashboard.panel("c1"), w.dashboard.panel("wf")
        assert list(c1.curve_keys()) == [] and wf._src_key is None
        backfilled = []
        real = w.dashboard._on_display
        w.dashboard._on_display = lambda k, p: (backfilled.append((k, p.panel_id)),
                                                real(k, p))
        w.hub._hub_sources = [("hubdev/ch1", "ch1", "mbar", "scalar"),
                              ("hubdev/spec", "spec", "A", "trace")]
        w.dashboard.refresh_ports()                     # the catalog landed
        assert list(c1.curve_keys()) == ["hubdev/ch1"]
        assert wf._src_key == "hubdev/spec"
        assert sorted(backfilled) == [("hubdev/ch1", "c1"), ("hubdev/spec", "wf")]
        backfilled.clear()
        w.dashboard.refresh_ports()                     # nothing new: nothing redone
        assert backfilled == []
    finally:
        w.close()


@pytest.mark.ui
def test_the_backup_folder_dialog_asks_the_hub_off_the_gui_thread(qapp):
    """The hub backup folder dialog ran ListBackupFolders in its constructor and
    SetProjectBackup on 'Use this folder', on the GUI thread (10 s deadline each).
    Both go through the app's runner now: the tree says it is asking, the answer
    fills it, a hung hub reads as such, and 'Use this folder' waits disabled."""
    import grpc
    from ferrodac.ui.app import BackupFolderDialog
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QDialog, QDialogButtonBox

    class Deadline(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.DEADLINE_EXCEEDED

    class Client:
        def __init__(self):
            self.threads = []

        def list_folders(self, path=""):
            self.threads.append(threading.current_thread())
            if path == "slow":
                raise Deadline()
            return [{"name": "experiments", "path": "experiments", "project_id": "",
                     "project_name": "", "has_children": True},
                    {"name": "slow", "path": "slow", "project_id": "",
                     "project_name": "", "has_children": True}]

        def set_folder(self, pid, folder):
            self.threads.append(threading.current_thread())
            return {"ok": True, "claimed": False, "folder": folder, "detail": "",
                    "last_backup": ""}

    jobs, writes = [], []

    def run(fn, on_done, on_error, write=False):     # the app's runners, by hand
        jobs.append((fn, on_done, on_error))
        writes.append(write)

    def settle():
        while jobs:
            fn, on_done, on_error = jobs.pop(0)
            (kind, res), _s = _on_worker(fn)
            (on_done if kind == "ok" else on_error)(res)

    client = Client()
    dlg = BackupFolderDialog(client, "p1", "Proj", run=run)
    try:
        root = dlg._tree.invisibleRootItem()
        assert client.threads == [] and len(jobs) == 1          # nothing asked inline
        assert root.childCount() == 1 and "Asking the hub" in root.child(0).text(0)
        settle()
        assert [root.child(i).text(0) for i in range(root.childCount())] == [
            "experiments", "slow"]
        slow = root.child(1)
        slow.setExpanded(True)                                  # lazy-load → hung
        assert "Asking the hub" in slow.child(0).text(0)
        settle()
        assert "the hub did not answer in time" in dlg._sel.text()
        assert slow.childCount() == 1 and not slow.isExpanded()  # can ask again
        dlg._tree.setCurrentItem(root.child(0))
        dlg.show()
        dlg._use()
        assert not dlg._use_btn.isEnabled() and "asking the hub" in dlg._sel.text()
        # the hub applies the folder whatever the dialog does: no Cancel, Esc or
        # close meanwhile (the user would think nothing changed, review 2026-12-16)
        cancel = dlg.findChild(QDialogButtonBox).button(
            QDialogButtonBox.StandardButton.Cancel)
        assert not cancel.isEnabled()
        dlg.reject()
        QTest.keyClick(dlg, Qt.Key.Key_Escape)
        dlg.close()
        qapp.processEvents()
        assert dlg.isVisible() and dlg.result() == 0
        assert writes == [False, False, True]                  # the set: a task
        settle()
        assert "Backing up to experiments" in dlg.result_detail
        assert dlg.result() == QDialog.DialogCode.Accepted and not dlg.isVisible()
        assert all(t is not threading.main_thread() for t in client.threads)
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_the_backup_folder_dialog_without_a_read_pool_asks_off_the_gui_thread(
        qapp, make_window, monkeypatch):
    """No ReadService (the durable store did not open): the dialog's hub calls ran
    inline on the GUI thread again. They are app tasks then."""
    from qtpy.QtWidgets import QDialog

    class Client:
        def __init__(self):
            self.threads = []

        def list_folders(self, path=""):
            self.threads.append(threading.current_thread())
            return []

    w = make_window()
    try:
        if w._project_mgr.active is None:
            p = _hub_project(w)
            w._switch_project(p.id)
        client = Client()
        monkeypatch.setattr(w.hub, "_backup_client", client)
        monkeypatch.setattr(w, "reads", None)
        monkeypatch.setattr(QDialog, "exec", lambda self: 0)
        w._set_hub_backup_folder()
        assert _pump(qapp, 3.0, lambda: bool(client.threads))
        assert all(t is not threading.main_thread() for t in client.threads)
    finally:
        w.close()
