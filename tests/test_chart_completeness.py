"""Chart completeness (DESIGN §22 I-16): the pieces, one by one.

The end-to-end convergence (a Timeline load and gestures on a 200 ms and a 1 s hub,
a failing hub and the retry click, late hub data) runs on the frame-clock rig in
tests/test_chart_hub_flicker.py. Here: the hole rule the drawing is compared with
the coverage map by, the coverage map itself (Resolver.coverage_display), the
badge and the status-bar summary, and the export check (store.exportcheck) that
stops an export instead of writing it without hub data.
"""

import json
import os
import tempfile
import types

import numpy as np
import pytest

from ferrodac.store import RamTier, Resolver, ZarrStore
from ferrodac.store.exportcheck import CheckedExportReader, ExportIncomplete, span_text
from ferrodac.ui.chartcomplete import holes

BASE = 1_700_000_000.0


# -- the hole rule -------------------------------------------------------------------

def test_a_drawing_that_covers_its_span_has_no_hole():
    x = BASE + np.arange(0, 3600.0)                    # 1 Hz, raw
    assert holes(x, [(BASE, BASE + 3599.0)]) == []
    env = np.repeat(BASE + np.arange(0, 36000.0, 18.0), 2)   # an envelope: x twice
    assert holes(env, [(BASE, BASE + 35982.0)]) == []


def test_a_stretch_with_no_drawn_sample_is_a_hole_wider_than_the_cadence_and_30_s():
    x = BASE + np.arange(0, 3600.0)
    cut = x[(x < BASE + 1000) | (x > BASE + 1300)]     # five minutes missing
    assert holes(cut, [(BASE, BASE + 3599.0)]) == [(BASE + 999.0, BASE + 1301.0)]
    short = x[(x < BASE + 1000) | (x > BASE + 1020)]   # 20 s: the store never splits
    assert holes(short, [(BASE, BASE + 3599.0)]) == []   # there either (GAP_MIN_S)
    # nothing drawn at all in a covered stretch, and the edges count as samples
    assert holes([], [(BASE, BASE + 600.0)]) == [(BASE, BASE + 600.0)]
    assert holes(x[x > BASE + 400], [(BASE, BASE + 3599.0)]) == [(BASE, BASE + 401.0)]
    assert holes([], [(BASE, BASE + 20.0)]) == []      # too short to tell


def test_a_hole_is_measured_against_the_local_cadence():
    """A coarse stretch next to a fine one (a base beside a zoom detail) is no hole;
    a slow source's normal step is none either (8 x its cadence: the store's rule)."""
    fine = BASE + np.arange(0, 600.0, 0.5)
    coarse = BASE + 600.0 + np.arange(0, 7200.0, 40.0)
    assert holes(np.concatenate([fine, coarse]), [(BASE, BASE + 7760.0)]) == []
    slow = BASE + np.arange(0, 36000.0, 120.0)         # one sample every 2 min
    assert holes(slow, [(BASE, BASE + 35880.0)]) == []
    gone = slow[(slow < BASE + 10000) | (slow > BASE + 12000)]
    assert holes(gone, [(BASE, BASE + 35880.0)]) == [(BASE + 9960.0, BASE + 12120.0)]


# -- the coverage map ------------------------------------------------------------------

class _Hub:
    """A hub tier: coverage, coverage_fresh / coverage_last (the completeness
    check's), silent while `unknown` (it never answered)."""

    def __init__(self, cov, unknown=False):
        self.cov, self.unknown = cov, unknown
        self.asked = []

    def coverage(self, series):
        return [] if self.unknown else list(self.cov.get(series, []))

    def coverage_fresh(self, series):
        self.asked.append(series)
        return (None, 0.0) if self.unknown else (list(self.cov.get(series, [])), 0.0)

    def coverage_last(self, series):
        return None if self.unknown else list(self.cov.get(series, []))


def _store_with(key, t):
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source(key, name=key)
    st.append(key, t, np.ones_like(t), epoch="e0")
    st.finalize_rollups(key)
    return st


def test_the_coverage_map_is_the_local_store_and_the_hub_never_the_prefetch_cache():
    from ferrodac.core.history import HistoryBuffer
    from ferrodac.store import PrefetchCache
    from ferrodac.store.resolver import HUB_ANSWERED, HUB_CACHED
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([RamTier(HistoryBuffer()), st])
    cache = PrefetchCache()
    cache.add_scalar("hub/b", np.array([BASE + 500.0]), np.array([1.0]),
                     BASE, BASE + 1000.0)              # fetched 1000 s, one sample
    res.set_prefetch(cache)
    hub = _Hub({"hub/b": [(BASE + 400.0, BASE + 600.0)],
                "lab/a": [(BASE + 200.0, BASE + 300.0)]})
    res.set_remote(hub)
    m = res.coverage_display("hub/b")
    assert m.hub == HUB_ANSWERED and m.hub_known and not m.local
    assert m.intervals == [(BASE + 400.0, BASE + 600.0)]   # not the fetched range
    m = res.coverage_display("lab/a")
    assert m.hub == HUB_ANSWERED and m.local
    assert m.intervals == [(BASE, BASE + 99.0), (BASE + 200.0, BASE + 300.0)]
    assert hub.asked == ["hub/b", "lab/a"]             # asked now, past any TTL
    m = res.coverage_display("hub/b", ask_hub=False)   # its last answer, not asked
    assert m.hub == HUB_CACHED and m.hub_known and hub.asked == ["hub/b", "lab/a"]
    assert m.intervals == [(BASE + 400.0, BASE + 600.0)]


def test_a_hub_that_never_answered_is_told_apart_from_a_hub_that_holds_nothing():
    """Before: for a series this PC holds, a hub that never answered read as "the
    hub holds nothing" — known — and the chart said Complete over this PC's data
    alone (a reinstalled bench whose month the hub holds: an empty chart with ✓)."""
    from ferrodac.store.resolver import HUB_NONE, HUB_SILENT
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_Hub({}, unknown=True))
    m = res.coverage_display("hub/b")
    assert (m.intervals, m.hub, m.hub_known, m.local) == ([], HUB_SILENT, False, False)
    m = res.coverage_display("lab/a")
    assert m.hub == HUB_SILENT and not m.hub_known and m.local
    assert m.intervals == [(BASE, BASE + 99.0)]
    assert res.holds_locally("lab/a") and not res.holds_locally("hub/b")
    alone = Resolver([st])                             # no hub at all: the local map
    assert alone.coverage_display("lab/a").hub == HUB_NONE


def test_the_hub_tier_answers_the_check_fresh_and_keeps_its_last_answer():
    """HubReadTier.coverage_fresh asks past the TTL cache (a cached answer from before
    the chart's read is no comparison), and a failure keeps the last answer for
    coverage_last; coverage_last is None until the hub ever answered."""
    pytest.importorskip("grpc")
    import threading
    from ferrodac.net.readtier import HubReadTier

    class Stub:
        down = False
        calls = 0

        def GetCoverage(self, req, timeout=None):  # noqa: N802 — gRPC stub API
            Stub.calls += 1
            if self.down:
                raise RuntimeError("UNAVAILABLE")
            return types.SimpleNamespace(
                intervals=[types.SimpleNamespace(t0=1.0, t1=2.0)])

    t = HubReadTier.__new__(HubReadTier)
    t.stub, t.token, t.timeout = Stub(), "", 4.0
    t._cov_ttl, t._cov_cache, t._cov_inflight = 3.0, {}, set()
    t._cov_lock, t._reads = threading.Lock(), None
    assert t.coverage_last("k") is None
    t.stub.down = True
    assert t.coverage_fresh("k")[0] is None and t.coverage_last("k") is None
    t.stub.down = False
    assert t.coverage_fresh("k")[0] == [(1.0, 2.0)]
    assert t.coverage_fresh("k")[0] == [(1.0, 2.0)] and Stub.calls == 3   # no TTL
    t.stub.down = True
    got, took = t.coverage_fresh("k")
    assert got is None and took >= 0.0
    assert t.coverage_last("k") == [(1.0, 2.0)] and t.coverage("k") == [(1.0, 2.0)]


# -- the badge and the status bar --------------------------------------------------------

@pytest.mark.ui
def test_the_badge_sits_under_the_time_axis_never_over_the_data(qapp):
    """The badge sits in a strip under the time axis, at the right: it covers no
    data (it used to sit inside the plot's bottom-right corner — the newest, lowest
    pressure of a pump-down) and no tick label; the plot gives the strip back when
    it hides. "✓ Complete" (not a bare ✓); only "Incomplete — retry" clicks."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("lab/p1", types.SimpleNamespace(unit="", name="p1", label="p1"))
    p.resize(600, 300)
    p.show()
    qapp.processEvents()
    vb0 = p._pi.vb.sceneBoundingRect()
    clicks = []
    p.on_completeness_retry = lambda: clicks.append(1)
    assert p.completeness() is None and p.completeness_text() == ""
    p.set_completeness("loading", 73, "tip")
    assert p.completeness_text() == "Loading 73 %" and p.completeness() == ("loading", 73)
    assert p._done_btn.toolTip() == "tip"
    p._done_btn.click()
    p.set_completeness("complete", 100)
    assert p.completeness_text() == "✓ Complete"
    p._done_btn.click()
    assert clicks == []                                # only "Incomplete — retry" acts
    p.set_completeness("incomplete", 40)
    assert p.completeness_text() == "⚠ Incomplete — retry"
    p._done_btn.click()
    assert clicks == [1]
    qapp.processEvents()
    plot_area = p.plot.mapFromScene(p._pi.vb.sceneBoundingRect()).boundingRect()
    axis = p._pi.getAxis("bottom")
    g = p._done_btn.geometry()
    assert g.top() >= plot_area.bottom()               # below the data area ...
    labels = p.plot.mapFromScene(axis.mapRectToScene(axis.boundingRect())).boundingRect()
    assert g.top() >= labels.bottom() - 2              # ... and the tick labels
    assert g.right() <= p.plot.width() and g.left() > p.plot.width() // 2   # at the right
    assert p._pi.vb.sceneBoundingRect().height() < vb0.height()   # the strip's room
    p.set_load_state("lab/p1", "failed")               # the load label inside the plot
    qapp.processEvents()                               # names it; the badge retries
    assert p.load_text() == "⚠ Failed to load p1"
    assert not p._load_lbl.geometry().intersects(g)
    p.set_completeness(None)
    assert p.completeness() is None and not p._done_btn.isVisible()
    assert p.load_text() == "⚠ Failed to load p1 — pan or zoom to retry"
    qapp.processEvents()
    assert p._pi.vb.sceneBoundingRect().height() == vb0.height()  # given back
    p.close()


@pytest.mark.ui
def test_a_new_percent_changes_the_badge_s_text_not_its_style(qapp):
    """A drag moves the percent every frame: the badge (and the status-bar summary)
    used to re-parse its style sheet each time; now only a state change restyles."""
    from ferrodac.ui.chartstatus import ChartDataStatus
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("lab/p1", types.SimpleNamespace(unit="", name="p1", label="p1"))
    p.resize(600, 300)
    p.show()
    qapp.processEvents()
    p.set_completeness("loading", 10)
    styled = []
    btn = p._done_btn
    orig = btn.setStyleSheet
    btn.setStyleSheet = lambda css: (styled.append(css), orig(css))
    for pct in range(11, 60):
        p.set_completeness("loading", pct)
    assert styled == [] and p.completeness_text() == "Loading 59 %"
    p.set_completeness("incomplete", 59)
    assert len(styled) == 1
    w = ChartDataStatus()
    w.set_summary(("loading", 10, 0))
    wstyled = []
    worig = w.setStyleSheet
    w.setStyleSheet = lambda css: (wstyled.append(css), worig(css))
    for pct in range(11, 60):
        w.set_summary(("loading", pct, 0))
    assert wstyled == [] and w.text() == "Loading chart data 59 %"
    w.set_summary(("complete", 100, 0))
    assert len(wstyled) == 1
    p.close()


@pytest.mark.ui
def test_the_status_bar_summary_says_loaded_loading_or_incomplete(qapp):
    from ferrodac.ui.chartstatus import ChartDataStatus
    w = ChartDataStatus()
    asked = []
    w.on_retry = lambda: asked.append(1)
    assert w.isHidden()
    w.set_summary(("complete", 100, 0))
    assert w.text() == "✓ All chart data loaded" and not w.isHidden()
    w.click()
    w.set_summary(("loading", 73, 0))
    assert w.text() == "Loading chart data 73 %"
    w.click()
    assert asked == []
    w.set_summary(("incomplete", 40, 2))
    assert w.text() == "⚠ 2 charts incomplete — click to retry" and w.toolTip()
    w.click()
    assert asked == [1]
    w.set_summary(None)                                # LIVE: nothing to load
    assert w.isHidden()


@pytest.mark.ui
def test_the_status_bar_summary_stays_readable_on_a_light_palette(qapp):
    """The summary's colours came from the dark chart palette: on a light status bar
    the grey Loading and the green Complete were hard to read. Loading takes the
    status bar's own text colour; Complete and Incomplete are darker on a light
    palette (the app's own theme is dark: they stay as they were there)."""
    from qtpy.QtGui import QColor, QPalette
    from ferrodac.ui.chartstatus import ChartDataStatus
    w = ChartDataStatus()
    w.set_summary(("loading", 10, 0))
    assert "color" not in w.styleSheet()               # the status bar's text colour
    w.set_summary(("complete", 100, 0))
    dark_css = w.styleSheet()
    light = QPalette(w.palette())
    light.setColor(QPalette.ColorRole.Window, QColor("#efefef"))
    w2 = ChartDataStatus()
    w2.setPalette(light)
    w2.set_summary(("complete", 100, 0))
    assert "#1a7f37" in w2.styleSheet()
    dark = QPalette(w.palette())
    dark.setColor(QPalette.ColorRole.Window, QColor("#11151c"))
    w3 = ChartDataStatus()
    w3.setPalette(dark)
    w3.set_summary(("complete", 100, 0))
    assert "#3fb950" in w3.styleSheet() and dark_css


@pytest.mark.ui
def test_the_main_window_shows_the_summary_only_while_parked(qapp, make_window):
    w = make_window()
    try:
        assert w.chart_complete is not None
        assert w.chart_feed.on_change is not None
        w._tc_live_tick()                              # live: hidden
        assert w._chart_data_status.isHidden() and w.chart_complete.summary() is None
    finally:
        w.close()


# -- the export check ---------------------------------------------------------------------

class _DeadHub:
    """A hub tier whose ReadRaw fails (HubReadError naming the page), and whose
    GetCoverage fails while `cov_down` (coverage_strict raises)."""

    def __init__(self, cov, cov_down=False):
        self.cov, self.cov_down = cov, cov_down

    def coverage(self, series):
        return list(self.cov.get(series, []))

    def coverage_strict(self, series):
        from ferrodac.net.readtier import HubReadError
        if self.cov_down:
            raise HubReadError(f"hub coverage of {series}: UNAVAILABLE", series=series)
        return self.coverage(series)

    def cached_coverage(self, series):
        return []

    def query(self, series, t0, t1, max_points=2000):
        return np.array([]), np.array([])

    def read_raw(self, series, t0, t1):
        return np.array([]), np.array([])

    def read_raw_bulk(self, series, t0, t1):
        from ferrodac.net.readtier import HubReadError
        raise HubReadError(f"hub read of {series} [{t0!r}, {t1!r}]: DEADLINE_EXCEEDED",
                           series=series, span=(t0, t1))


def test_a_hub_read_that_fails_stops_the_export_naming_the_channel_and_the_span(tmp_path):
    pytest.importorskip("grpc")
    from ferrodac.store import export_window
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_DeadHub({"hub/b": [(BASE + 20.0, BASE + 80.0)]}))
    sources = {"lab/a": {"name": "Chamber", "unit": "mbar"},
               "hub/b": {"name": "Foreline", "unit": "mbar"}}
    reader = CheckedExportReader(res, {k: m["name"] for k, m in sources.items()})
    with pytest.raises(ExportIncomplete) as ei:
        export_window(str(tmp_path / "x"), sources, reader, BASE, BASE + 100.0)
    msg = str(ei.value)
    assert "Foreline (hub/b)" in msg and span_text(BASE + 20.0, BASE + 80.0) in msg
    assert msg.startswith("Foreline (hub/b) could not be read from the hub for")
    assert "DEADLINE_EXCEEDED" not in msg              # the hub's words: its cause
    assert "DEADLINE_EXCEEDED" in str(ei.value.__cause__)
    assert not os.path.exists(tmp_path / "x" / "data.csv")      # no incomplete file
    assert not os.path.exists(tmp_path / "x" / "manifest.json")


def test_an_unknown_hub_coverage_stops_the_export_of_a_series_only_the_hub_holds(tmp_path):
    """Before: the export went on with the hub's last-known coverage (none) and wrote
    a data.csv without the hub's data, a warning in manifest.json only — export.csv
    through the local API dropped even that."""
    pytest.importorskip("grpc")
    from ferrodac.store import export_window
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_DeadHub({}, cov_down=True))
    reader = CheckedExportReader(res, {"hub/b": "Foreline"})
    with pytest.raises(ExportIncomplete) as ei:
        export_window(str(tmp_path / "x"), {"hub/b": {"name": "Foreline"}}, reader,
                      BASE, BASE + 100.0)
    assert "Foreline (hub/b)" in str(ei.value)
    assert str(ei.value).startswith("the hub could not be reached, so Foreline")
    assert "UNAVAILABLE" not in str(ei.value)          # the gRPC words: the log's
    # a series this PC holds: the local data is exported, the gap in what is known
    # is a manifest warning, as before
    man = export_window(str(tmp_path / "y"), {"lab/a": {"name": "Chamber"}}, reader,
                        BASE, BASE + 100.0)
    assert man["sources"][0]["samples"] == 100
    assert any("hub coverage unavailable" in w for w in man["warnings"])
    with open(tmp_path / "y" / "manifest.json", encoding="utf-8") as fh:
        assert json.load(fh)["warnings"] == man["warnings"]


# -- the map job on a hung or slow hub (real ReadService, real threads) ------------------

class _ClockedHub:
    """A hub's GetCoverage that answers at once, sits on its deadline and fails
    (`hung`), or answers after `slow` seconds; counts the calls and the most in
    flight at once."""

    def __init__(self, deadline):
        import threading
        self.deadline, self.hung, self.slow = deadline, False, 0.0
        self.calls, self.inflight, self.peak = 0, 0, 0
        self.busy = []                                 # (start, end) of each call
        self._lock = threading.Lock()

    def GetCoverage(self, req, timeout=None):          # noqa: N802 — gRPC stub API
        import time as _t
        with self._lock:
            self.calls += 1
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
        t0 = _t.monotonic()
        try:
            if self.hung:
                _t.sleep(self.deadline)
                raise RuntimeError("DEADLINE_EXCEEDED")
            if self.slow:
                _t.sleep(self.slow)
            return types.SimpleNamespace(
                intervals=[types.SimpleNamespace(t0=BASE, t1=BASE + 1000.0)])
        finally:
            with self._lock:
                self.inflight -= 1
                self.busy.append((t0, _t.monotonic()))


def _check_rig(monkeypatch, n_keys=12, deadline=0.2):
    """ChartCompleteness over a real ReadService (2 workers), a real Resolver and a
    real HubReadTier whose stub is _ClockedHub; the charts are fakes (n_keys / 2
    charts of two hub curves, each read and drawn over [BASE, BASE + 1000]). Time
    scaled ~1:20: the RPC deadline `deadline` (4 s), the hung threshold, the job
    budget and the backoff with it."""
    pytest.importorskip("grpc")
    import queue
    import threading
    import time as _t
    from ferrodac.core.history import HistoryBuffer
    from ferrodac.net.readtier import HubReadTier
    from ferrodac.store.asyncread import ReadService
    from ferrodac.store.replay import Mode
    from ferrodac.ui import chartcomplete as cc_mod
    for name, val in (("_HUNG_RPC_S", deadline / 2), ("_JOB_BUDGET_S", 5 * deadline),
                      ("_BACKOFF_S", 8 * deadline), ("_RECHECK_S", deadline),
                      ("_SILENT_RECHECK_S", deadline)):
        monkeypatch.setattr(cc_mod, name, val, raising=False)
    stub = _ClockedHub(deadline)
    hub = HubReadTier.__new__(HubReadTier)
    hub.stub, hub.token, hub.timeout, hub.bulk_timeout = stub, "", deadline, 3.0
    hub.page_values, hub._dtypes, hub._cov_ttl = 500_000, None, 0.0
    hub._cov_cache, hub._cov_inflight = {}, set()
    hub._cov_lock, hub._reads = threading.Lock(), None
    res = Resolver([RamTier(HistoryBuffer())])
    res.set_remote(hub)
    gui = queue.Queue()
    reads = ReadService(res, deliver=gui.put, max_workers=2)
    keys = [f"hub/k{i}" for i in range(n_keys)]
    t_read = _t.monotonic()

    class Feed:
        on_change = None
        generation = 0
        clock = staticmethod(_t.monotonic)

        def owned_keys(self, p):
            return list(p.keys)

        def asked_until(self, p):
            return float("inf")

        def wanted_view(self, p):
            return None

        def read_state(self, p, k):
            return {"inflight": [], "due": False, "served": [(BASE, BASE + 1000.0)],
                    "failed": [], "retrying": [], "settled": t_read}

        def reread(self, *a):
            return False

        def retry(self, *a):
            return 0

    class Panel:
        def __init__(self, ks):
            self.keys, self.badge = ks, None

        def set_window_curve(self, *a, **k):
            pass

        def x_view(self):
            return BASE, BASE + 1000.0

        def drawn_x(self, k, a, b):
            return BASE + np.arange(0.0, 1001.0)

        def curve_keys(self):
            return list(self.keys)

        def curve_name(self, k):
            return k

        def set_completeness(self, state, pct=None, tip=""):
            self.badge = state

    panels = [Panel(keys[i:i + 2]) for i in range(0, n_keys, 2)]
    tc = types.SimpleNamespace(mode=Mode.PARKED)
    cc = cc_mod.ChartCompleteness(Feed(), resolver=lambda: res, reads=lambda: reads,
                                  time_context=lambda: tc, panels=lambda: panels)
    waits: list = []

    def pump(seconds, probe=False):
        """The GUI thread: the check every 25 ms, a LOCAL read (no hub) every 50 ms
        when `probe`, deliveries run; returns the local reads' waits."""
        end = _t.monotonic() + seconds
        nxt_check = nxt_probe = 0.0
        out = []
        while _t.monotonic() < end:
            now = _t.monotonic()
            if now >= nxt_check:
                cc.check()
                nxt_check = now + 0.025
            if probe and now >= nxt_probe:
                t0 = now
                reads.call(lambda: None, key=("local", t0),
                           on_result=lambda _r, t0=t0: out.append(_t.monotonic() - t0))
                nxt_probe = now + 0.05
            try:
                gui.get(timeout=0.005)()
            except queue.Empty:
                pass
        waits.extend(out)
        return out

    return types.SimpleNamespace(cc=cc, stub=stub, panels=panels, pump=pump,
                                 reads=reads, deadline=deadline)


def test_a_hung_hub_holds_one_read_worker_for_one_deadline_per_backoff(monkeypatch):
    """helios froze (2026-12-08): every GetCoverage sat on its 4 s deadline. The
    map job asked every curve one after another (12 curves: 48 s on one worker),
    and a job not answered after 30 s was asked AGAIN while the first still ran:
    both read workers held, local chart reads waiting ~1 min. Now one job at a
    time, it stops at the first ask that sat on its deadline, and the hub is asked
    again only once per backoff: a local read never waits, the charts that were
    complete stay complete (their comparison still holds), and once the hub answers
    again the map is fresh within a backoff."""
    import time as _t
    from ferrodac.ui.chartcomplete import COMPLETE
    r = _check_rig(monkeypatch)
    try:
        r.pump(1.0)
        assert {p.badge for p in r.panels} == {COMPLETE}
        r.stub.hung = True
        n0 = len(r.stub.busy)
        t0 = _t.monotonic()
        lat = r.pump(25 * r.deadline, probe=True)      # 5 s: ~2.5 backoffs
        hung_for = _t.monotonic() - t0
        assert r.stub.peak == 1                        # never two asks at once
        held = sum(b - a for a, b in r.stub.busy[n0:])
        # one deadline per backoff (8 deadlines), plus the first: 4 of 25 deadlines
        assert held <= r.deadline * (hung_for / (8 * r.deadline) + 1.5), held
        assert lat and max(lat) < 0.1, max(lat)        # a local read never waited
        assert {p.badge for p in r.panels} == {COMPLETE}
        r.stub.hung = False
        r.pump(10 * r.deadline)                        # a backoff and a bit
        assert not r.cc.busy()
        assert all(r.cc._cov[k].fresh_at > t0 + hung_for for k in r.cc._cov)
    finally:
        r.reads._pool.shutdown(wait=True)


def test_a_slow_hub_is_asked_in_short_jobs_and_every_chart_completes(monkeypatch):
    """A hub that answers each GetCoverage only just within its deadline (a 1 s hub
    at a 4 s deadline is a quarter of that; this is the worst that still answers):
    the job used to ask every curve in one go (12 curves: 12 asks on one worker
    before any chart could change) and the periodic re-asks of the first curves
    could starve the last ones. Now a job stops asking after its budget, the next
    goes on with the longest unasked: one ask at a time, local reads never wait,
    and every chart reaches Complete."""
    from ferrodac.ui.chartcomplete import COMPLETE
    r = _check_rig(monkeypatch)
    done = []
    orig = r.cc._cov_done
    r.cc._cov_done = lambda *a: (done.append(len(r.stub.busy)), orig(*a))
    try:
        r.stub.slow = r.deadline
        lat = r.pump(12 * 1.2 * r.deadline + 1.0, probe=True)
        assert {p.badge for p in r.panels} == {COMPLETE}
        assert r.stub.peak == 1
        assert lat and max(lat) < 0.1, max(lat)
        first = [n for n in done if n <= 12]           # the jobs of the first round
        assert len(first) >= 2 and all(b - a <= 6 for a, b in
                                       zip([0] + first, first, strict=False)), done
    finally:
        r.reads._pool.shutdown(wait=True)


# -- the check, synchronously: what the states mean --------------------------------------

class _SyncReads:
    """ReadService.call, run at once on this thread (its delivery too)."""

    def call(self, fn, *, key, on_result=None, on_error=None):
        try:
            res = fn()
        except Exception as exc:                       # noqa: BLE001 — handed back
            if on_error is not None:
                on_error(exc)
            return
        if on_result is not None:
            on_result(res)


def _sync_check(resolver, keys, now):
    """ChartCompleteness over fakes: one chart of `keys`, each read and drawn over
    [BASE, BASE + 99] (1 Hz), its last read settled at 1.0; the feed's clock is
    `now[0]`."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import ChartCompleteness

    class Feed:
        on_change = None
        generation = 0

        def clock(self):
            return now[0]

        def owned_keys(self, p):
            return list(keys)

        def asked_until(self, p):
            return float("inf")

        def wanted_view(self, p):
            return None

        def read_state(self, p, k):
            return {"inflight": [], "due": False, "served": [(BASE, BASE + 99.0)],
                    "failed": [], "retrying": [], "settled": 1.0}

        def reread(self, *a):
            return False

        def retry(self, *a):
            return 0

    class Panel:
        def set_window_curve(self, *a, **k):
            pass

        def x_view(self):
            return BASE, BASE + 99.0

        def drawn_x(self, k, a, b):
            return BASE + np.arange(0.0, 100.0)

        def curve_keys(self):
            return list(keys)

        def curve_name(self, k):
            return k

        def set_completeness(self, state, pct=None, tip=""):
            self.badge, self.tip = state, tip

    panel = Panel()
    tc = types.SimpleNamespace(mode=Mode.PARKED)
    cc = ChartCompleteness(Feed(), resolver=lambda: resolver, reads=lambda: _SyncReads(),
                           time_context=lambda: tc, panels=lambda: [panel])
    return cc, panel


def test_this_pc_s_own_data_is_not_complete_while_the_hub_never_answered():
    """A bench whose local store was pruned (or reinstalled) starts while the hub is
    down: its own channel is held locally, and the hub's unknown coverage used to
    read as "the hub holds nothing" — ✓ "checked against the hub" over an empty
    month. Now: Incomplete, saying only this PC's data could be checked; once the
    hub answers it is compared again by itself (no click) and Complete."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    hub = _Hub({"lab/a": [(BASE, BASE + 99.0)]}, unknown=True)
    res.set_remote(hub)
    now = [5.0]
    cc, panel = _sync_check(res, ["lab/a"], now)
    cc.check()
    cc.check()
    assert panel.badge == INCOMPLETE, cc.state(panel)
    assert "only this PC's data could be checked" in panel.tip
    assert "checked against the list" not in panel.tip
    hub.unknown = False                                # the hub is back
    now[0] = 20.0                                      # past the silent re-ask
    cc.check()
    cc.check()
    assert panel.badge == COMPLETE, cc.state(panel)
    assert "checked against the list of stretches the hub and this PC" in panel.tip
    alone = Resolver([st])                             # no hub at all: this PC's map
    cc2, panel2 = _sync_check(alone, ["lab/a"], [5.0])
    cc2.check()
    cc2.check()
    assert panel2.badge == COMPLETE


def test_one_curve_whose_map_fails_leaves_the_others_complete():
    """A curve whose coverage could not be read (a damaged local source) used to
    fail the whole map job: every chart said Incomplete. Now only that curve is."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    orig = res.coverage_display

    def display(series, ask_hub=True):
        if series == "lab/bad":
            raise OSError("a damaged chunk")
        return orig(series, ask_hub=ask_hub)
    res.coverage_display = display
    now = [5.0]
    cc, panel = _sync_check(res, ["lab/a", "lab/bad"], now)
    cc.check()
    cc.check()
    chk = cc.state(panel)
    assert {c.key: c.state for c in chk.curves} == {"lab/a": COMPLETE,
                                                    "lab/bad": INCOMPLETE}
    assert "lab/bad: its list of stretches could not be read" in panel.tip


def test_the_tooltip_names_the_curves_the_check_does_not_count():
    """Processor outputs are drawn from the replay re-stream and not checked: the
    badge said ✓ with nothing to tell them apart. The tooltip names them."""
    from ferrodac.ui.chartcomplete import COMPLETE
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    cc, panel = _sync_check(Resolver([st]), ["lab/a"], [5.0])
    panel.curve_keys = lambda: ["lab/a", "calc/leak"]
    panel.curve_name = lambda k: {"calc/leak": "Leak rate"}.get(k, k)
    cc.check()
    cc.check()
    assert panel.badge == COMPLETE
    assert "Not checked: Leak rate" in panel.tip


def test_a_local_store_error_is_not_reported_as_a_hub_failure(tmp_path):
    """The export check wrapped EVERY read error as "could not be read from the
    hub": a damaged local chunk sent the user to blame the hub. Only a hub read's
    failure is named so; anything else propagates as it is."""
    pytest.importorskip("grpc")
    from ferrodac.store import export_window
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])

    def broken(*a, **k):
        raise OSError("a damaged chunk in lab/a")
    st.read_raw = broken
    reader = CheckedExportReader(res, {"lab/a": "Chamber"})
    with pytest.raises(OSError, match="a damaged chunk"):
        export_window(str(tmp_path / "x"), {"lab/a": {"name": "Chamber"}}, reader,
                      BASE, BASE + 100.0)


def test_a_stopped_export_removes_only_what_it_wrote(tmp_path):
    """An export that stops leaves nothing that looks like an export: a folder it
    made is removed (it used to stay, empty or with the trace files written before
    the failure); in a folder that was there, only what it added goes."""
    pytest.importorskip("grpc")
    from ferrodac.store.exportcheck import export_checked
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_DeadHub({"hub/b": [(BASE + 20.0, BASE + 80.0)]}))
    sources = {"lab/a": {"name": "Chamber"}, "hub/b": {"name": "Foreline"}}
    with pytest.raises(ExportIncomplete):
        export_checked(str(tmp_path / "new"), sources, res, BASE, BASE + 100.0)
    assert not (tmp_path / "new").exists()
    run = tmp_path / "run"
    (run / "plots").mkdir(parents=True)
    (run / "data.csv").write_text("an earlier export\n")
    with pytest.raises(ExportIncomplete):
        export_checked(str(run), sources, res, BASE, BASE + 100.0)
    assert sorted(os.listdir(run)) == ["data.csv", "plots"]
    assert (run / "data.csv").read_text() == "an earlier export\n"
    man = export_checked(str(tmp_path / "ok"), {"lab/a": {"name": "Chamber"}}, res,
                         BASE, BASE + 100.0)
    assert man["sources"][0]["samples"] == 100 and (tmp_path / "ok" / "data.csv").exists()
