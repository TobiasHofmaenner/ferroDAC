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
    w.set_summary(("complete", 100, 0, 0))
    assert w.text() == "✓ All chart curves loaded" and not w.isHidden()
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

        checked_keys = owned_keys                      # PARKED: the owned curves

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


def _sync_check(resolver, keys, now, **kw):
    """ChartCompleteness over fakes: one chart of `keys`, each read and drawn over
    [BASE, BASE + 99] (1 Hz), its last read settled at 1.0; the feed's clock is
    `now[0]`; `kw` goes to ChartCompleteness."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import ChartCompleteness

    class Feed:
        on_change = None
        generation = 0

        def clock(self):
            return now[0]

        def owned_keys(self, p):
            return list(keys)

        checked_keys = owned_keys                      # PARKED: the owned curves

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

        def set_completeness(self, state, pct=None, tip="", label=None):
            self.badge, self.tip, self.label = state, tip, label

    panel = Panel()
    tc = types.SimpleNamespace(mode=Mode.PARKED)
    cc = ChartCompleteness(Feed(), resolver=lambda: resolver, reads=lambda: _SyncReads(),
                           time_context=lambda: tc, panels=lambda: [panel], **kw)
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
    badge said ✓ with nothing to tell them apart. The tooltip names them — in words
    true in every mode it shows in: a held LIVE chart's processor curves are
    computed live, nothing replays (review of the live-zoom badge, 2026-12-17)."""
    from ferrodac.ui.chartcomplete import COMPLETE
    from ferrodac.ui.chartstatus import _TIPS
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    cc, panel = _sync_check(Resolver([st]), ["lab/a"], [5.0])
    panel.curve_keys = lambda: ["lab/a", "calc/leak"]
    panel.curve_name = lambda k: {"calc/leak": "Leak rate"}.get(k, k)
    cc.check()
    cc.check()
    assert panel.badge == COMPLETE
    assert "Not checked: Leak rate (computed by a processor" in panel.tip
    assert "replay" not in panel.tip and "replay" not in _TIPS[COMPLETE]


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


# -- the merge gate's second round (2026-12-16) -------------------------------------------

class _LastHub(_DeadHub):
    """_DeadHub with the hub tier's coverage_last: `last` per series, None (absent):
    the hub never said what it holds for it."""

    def __init__(self, cov, last, cov_down=True):
        super().__init__(cov, cov_down=cov_down)
        self.last = last

    def coverage_last(self, series):
        v = self.last.get(series)
        return None if v is None else list(v)

    def cached_coverage(self, series):
        return list(self.last.get(series) or [])


def test_a_hub_coverage_never_known_stops_only_a_watched_export_source(tmp_path):
    """The stop rule (a hub coverage that could not be fetched, for a source no local
    tier holds) fired for every such key: a trend cursor's output (stored nowhere —
    no tier and no hub ever holds it) and every channel of the cached hub catalog
    (every bench's, years old). During any hub outage every export on every bench
    stopped, the one at Stop too, blaming the hub. Now it stops only for a source
    the caller watches (the app: the channels from elsewhere its charts show) whose
    coverage the hub never gave; anything else is a manifest warning, as before."""
    pytest.importorskip("grpc")
    from ferrodac.store.exportcheck import export_checked
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_LastHub({}, {"hub/old": [(BASE - 9000.0, BASE - 8000.0)]}))
    sources = {"lab/a": {"name": "Chamber"}, "cur/cur1": {"name": "m/z 28"},
               "bench3/tc": {"name": "TC 3"}, "hub/old": {"name": "Old gauge"}}
    # watched, but the hub said what it holds (nothing in this window): a warning
    man = export_checked(str(tmp_path / "x"), sources, res, BASE, BASE + 100.0,
                         watched={"hub/old"})
    assert [s["key"] for s in man["sources"]] == ["lab/a"]
    assert (tmp_path / "x" / "data.csv").exists()
    warned = {w.split(":")[0] for w in man["warnings"]}
    assert warned == {"lab/a", "cur/cur1", "bench3/tc", "hub/old"}, man["warnings"]
    # watched, and the hub never said: only the hub may hold it — it stops
    with pytest.raises(ExportIncomplete, match=r"so TC 3 \(bench3/tc\) for"):
        export_checked(str(tmp_path / "y"), sources, res, BASE, BASE + 100.0,
                       watched={"bench3/tc", "hub/old"})
    assert not (tmp_path / "y").exists()


def test_with_the_hub_detached_a_watched_channel_this_pc_lacks_is_a_warning(tmp_path):
    """A bench that pressed Disconnect (helios hung) exported a colleague's channel
    from its charts as nothing at all, without a word. Now the manifest says so."""
    from ferrodac.store.exportcheck import export_checked
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])                               # no hub tier attached
    sources = {"lab/a": {"name": "Chamber"}, "hub/b": {"name": "Foreline"}}
    man = export_checked(str(tmp_path / "x"), sources, res, BASE, BASE + 100.0,
                         watched={"hub/b"}, hub_configured=True)
    assert man["warnings"] == ["hub/b: the hub is not connected, so only this PC's "
                               "data was exported (it holds none for this channel)"]
    man = export_checked(str(tmp_path / "y"), sources, res, BASE, BASE + 100.0,
                         watched={"hub/b"})            # no hub set up: nothing to say
    assert "warnings" not in man


class _WriterMidExport:
    """A resolver whose read of `dev/a` (this PC's) lets ANOTHER writer put files in
    `dest` (the project sync, a colleague's plots, another export finishing), then
    whose hub read of `hub/b` fails."""

    def __init__(self, dest):
        self.dest = dest

    def holds_locally(self, key):
        return True

    def read_raw_strict(self, key, t0, t1, problems=None):
        from ferrodac.net.readtier import HubReadError
        if key == "dev/a":
            os.makedirs(os.path.join(self.dest, "LabNotes"), exist_ok=True)
            with open(os.path.join(self.dest, "LabNotes", "run.md"), "w") as fh:
                fh.write("typed meanwhile")
            for name in ("colleague_photo.jpg", "data.csv", "manifest.json"):
                with open(os.path.join(self.dest, name), "w") as fh:
                    fh.write("another writer's")
            return np.arange(5.0), np.arange(5.0)
        raise HubReadError("hub read of hub/b: DEADLINE_EXCEEDED", series=key,
                           span=(t0, t1))

    def read_raw_trace_strict(self, key, t0, t1, problems=None):
        if key == "rga/s":                             # written before the failure
            return [(np.array([1.0, 2.0]), np.ones((2, 3)), np.arange(3.0))]
        return []


@pytest.mark.parametrize("existed", [True, False])
def test_a_stopped_export_never_removes_what_another_writer_put_in_the_folder(
        tmp_path, existed):
    """The cleanup of a stopped export removed every entry that appeared in the
    folder while it ran (rmtree for a folder; the whole folder when it made it): a
    colleague's file the project sync pulled into reports/<run>/, the bundle of
    another export that finished meanwhile — committed and pushed as deleted. Now
    the export writes in a staging folder and removes only that."""
    from ferrodac.store.exportcheck import export_checked
    dest = tmp_path / "run"
    if existed:
        dest.mkdir()
        (dest / "notes_before.txt").write_text("mine, before")
    sources = {"rga/s": {"name": "RGA", "dtype": "trace"}, "dev/a": {"name": "A"},
               "hub/b": {"name": "B"}}
    with pytest.raises(ExportIncomplete, match=r"B \(hub/b\) could not be read"):
        export_checked(str(dest), sources, _WriterMidExport(str(dest)), 0.0, 10.0)
    left = sorted(os.listdir(dest))
    want = ["LabNotes", "colleague_photo.jpg", "data.csv", "manifest.json"]
    assert left == sorted(want + (["notes_before.txt"] if existed else [])), left
    assert (dest / "LabNotes" / "run.md").read_text() == "typed meanwhile"
    assert (dest / "data.csv").read_text() == "another writer's"   # not the export's


def test_an_export_that_fails_writing_leaves_no_half_written_bundle(tmp_path,
                                                                     monkeypatch):
    """A failure other than a hub read (a full disk while data.csv is written) left a
    truncated data.csv and the trace files in reports/run_… — the next boundary
    commit pushed them to every collaborator. Now nothing of it reaches the folder."""
    import errno
    from ferrodac.store import export as export_mod
    from ferrodac.store.exportcheck import export_checked
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])

    def full(path, *a, **k):
        with open(path, "w") as fh:
            fh.write("time_iso,")
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(export_mod, "_write_scalars", full)
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(OSError, match="No space left"):
        export_checked(str(run), {"lab/a": {"name": "Chamber"}}, res, BASE, BASE + 100.0)
    assert os.listdir(run) == []
    with pytest.raises(OSError, match="No space left"):
        export_checked(str(tmp_path / "new"), {"lab/a": {"name": "Chamber"}}, res, BASE,
                       BASE + 100.0)
    assert not (tmp_path / "new").exists()


def test_with_no_hub_attached_complete_says_what_it_was_checked_against():
    """A PC with a hub set up but not attached (Disconnect pressed while helios hung,
    which also turns autoconnect off) said "✓ Complete — checked against the list of
    stretches the hub and this PC hold data for" over a chart missing the hub's
    data, while the same PC with the hub attached but down said Incomplete. Now it
    says Incomplete — only this PC's data could be checked — as with the hub down;
    a PC with no hub set up is Complete, checked against this PC's list only."""
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])                               # no hub tier
    cc, panel = _sync_check(res, ["lab/a"], [5.0])     # no hub set up (the default)
    cc.check()
    cc.check()
    assert panel.badge == COMPLETE
    assert "checked against the list of stretches this PC holds data for" in panel.tip
    assert "the hub" not in panel.tip
    cc2, panel2 = _sync_check(res, ["lab/a"], [5.0], hub_configured=lambda: True)
    cc2.check()
    cc2.check()
    assert panel2.badge == INCOMPLETE
    assert "the hub is not connected, so only this PC's data could be checked" \
        in panel2.tip


@pytest.mark.ui
def test_a_complete_chart_with_curves_it_does_not_check_shows_no_bare_tick(qapp):
    """A chart whose computed curve had nothing drawn at all said "✓ Complete" and the
    status bar "✓ All chart data loaded" (waterfalls and spectra not counted either):
    the very claim the check exists to make true. Now the badge says "✓ Stored data
    complete", the status bar counts the curves not checked and says chart curves."""
    from ferrodac.ui.chartcomplete import COMPLETE
    from ferrodac.ui.chartstatus import ChartDataStatus
    from ferrodac.ui.panels import ChartPanel
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    cc, panel = _sync_check(Resolver([st]), ["lab/a"], [5.0])
    panel.curve_keys = lambda: ["lab/a", "calc/leak"]
    panel.curve_name = lambda k: {"calc/leak": "Leak rate"}.get(k, k)
    bar = ChartDataStatus()
    cc.on_summary = bar.set_summary
    cc.check()
    cc.check()
    assert panel.badge == COMPLETE and panel.label == "✓ Stored data complete"
    assert "drawn for each stored curve" in panel.tip
    assert cc.summary() == (COMPLETE, 100, 0, 1)
    assert bar.text() == "✓ Stored chart curves loaded · 1 not checked"
    real = ChartPanel()
    real.set_completeness(COMPLETE, 100, "tip", label="✓ Stored data complete")
    assert real.completeness_text() == "✓ Stored data complete"
    real.set_completeness(COMPLETE, 100, "tip")
    assert real.completeness_text() == "✓ Complete"
    real.deleteLater()


class _QueuedReads:
    """ReadService.call whose job runs (and lands) only when the test says so."""

    def __init__(self):
        self.pending = []

    def call(self, fn, *, key, on_result=None, on_error=None):
        self.pending.append((fn, on_result))

    def land(self):
        while self.pending:
            fn, cb = self.pending.pop(0)
            cb(fn())


def _queued_check(keys, now, took=0.0):
    """ChartCompleteness over fakes (one chart of hub-only `keys`, drawn over [0, 1000],
    read settled at 0), the map jobs queued (_QueuedReads); every ask of the hub is
    logged in `asks` [(now, key)] and takes `took` seconds of the worker."""
    import time as _t
    from ferrodac.store.replay import Mode
    from ferrodac.store.resolver import HUB_ANSWERED, HUB_CACHED, CoverageMap
    from ferrodac.ui.chartcomplete import ChartCompleteness
    asks = []

    class Res:
        def coverage_display(self, k, ask_hub=True):
            if not ask_hub:                            # its last answer, not asked
                return CoverageMap([(0.0, 1000.0)], False, HUB_CACHED, True, 0.0)
            asks.append((now[0], k))
            if took:
                _t.sleep(took)
            return CoverageMap([(0.0, 1000.0)], False, HUB_ANSWERED, True, took)

    class Feed:
        on_change = None
        generation = 0
        clock = staticmethod(lambda: now[0])

        def owned_keys(self, p):
            return list(keys)

        checked_keys = owned_keys                      # PARKED: the owned curves

        def asked_until(self, p):
            return float("inf")

        def wanted_view(self, p):
            return None

        def read_state(self, p, k):
            return {"inflight": [], "due": False, "served": [(0.0, 1000.0)],
                    "failed": [], "retrying": [], "settled": 0.0}

        def reread(self, *a):
            return False

        def retry(self, *a):
            return 0

    class Panel:
        badge = None

        def set_window_curve(self, *a, **k):
            pass

        def x_view(self):
            return 0.0, 1000.0

        def drawn_x(self, k, a, b):
            return np.arange(0.0, 1001.0)

        def curve_keys(self):
            return list(keys)

        def curve_name(self, k):
            return k

        def set_completeness(self, s, pct=None, tip="", label=None):
            self.badge = s

    reads, panel = _QueuedReads(), Panel()
    cc = ChartCompleteness(Feed(), resolver=lambda: Res(), reads=lambda: reads,
                           time_context=lambda: types.SimpleNamespace(mode=Mode.PARKED),
                           panels=lambda: [panel])
    return cc, panel, reads, asks


def test_a_tick_during_a_running_map_job_does_not_ask_its_keys_twice():
    """The 500 ms tick that ran while a periodic re-ask was on the worker found the
    keys' stamps still old and wanted them again; when the job landed the next one
    went out at once for the same keys: every re-ask asked the hub twice."""
    from ferrodac.ui.chartcomplete import _RECHECK_S, COMPLETE
    now = [0.5]
    cc, panel, reads, asks = _queued_check(["hub/a", "hub/b"], now)
    cc.check()
    reads.land()                                       # the first map: complete
    assert panel.badge == COMPLETE
    asks.clear()
    now[0] = 0.5 + _RECHECK_S + 0.5
    cc.check()                                         # the periodic re-ask goes out
    now[0] += 0.5
    cc.check()                                         # a tick while it runs
    now[0] += 0.1
    reads.land()                                       # it lands ...
    reads.land()                                       # ... and nothing more is asked
    assert sorted(k for _, k in asks) == ["hub/a", "hub/b"], asks
    assert panel.badge == COMPLETE


def test_periodic_re_asks_pause_after_a_slow_map_job(monkeypatch):
    """On a slow hub that still answers, the jobs ran back to back: each stopped at
    its budget, the keys past it went into the next job at once — one read worker
    busy with GetCoverage all the time, and a local read waiting up to a hub latency
    whenever the other one served a hub chart read. A job of re-asks now waits
    _DUTY_K times the last job's length; a curve not compared yet is asked at once."""
    from ferrodac.ui import chartcomplete as cc_mod
    monkeypatch.setattr(cc_mod, "_JOB_BUDGET_S", 0.001)   # one ask per job
    now = [0.5]
    keys = ["hub/a", "hub/b", "hub/c", "hub/d"]
    cc, panel, reads, asks = _queued_check(keys, now, took=0.02)
    for _ in range(len(keys) + 1):                     # first maps: at once, no pause
        cc.check()
        reads.land()
    assert len(asks) == len(keys) and panel.badge == cc_mod.COMPLETE
    asks.clear()
    now[0] += cc_mod._RECHECK_S + 1.0                  # every map due again
    cc.check()
    reads.land()                                       # one job: one ask ...
    assert len(asks) == 1, asks
    for _ in range(3):                                 # ... and no next one before
        cc.check()                                     #   its pause (feed clock)
        reads.land()
    assert len(asks) == 1, asks
    now[0] += cc_mod._DUTY_K * 0.5                     # past the pause (0.02 s x K)
    cc.check()
    reads.land()
    assert len(asks) == 2, asks


def test_the_map_job_does_not_ask_a_series_a_display_read_is_asking():
    """coverage_fresh skipped the tier's per-series in-flight guard that the display
    read's re-ask respects: on a hung hub the map job and a chart read could both
    sit on the same series' deadline, holding both read workers. Now it does not
    ask (None, None) and the map says the hub was not asked (HUB_CACHED)."""
    pytest.importorskip("grpc")
    import threading
    from ferrodac.core.history import HistoryBuffer
    from ferrodac.net.readtier import HubReadTier
    from ferrodac.store.resolver import HUB_CACHED

    class Stub:
        calls = 0

        def GetCoverage(self, req, timeout=None):  # noqa: N802 — gRPC stub API
            Stub.calls += 1
            return types.SimpleNamespace(
                intervals=[types.SimpleNamespace(t0=1.0, t1=2.0)])

    t = HubReadTier.__new__(HubReadTier)
    t.stub, t.token, t.timeout = Stub(), "", 4.0
    t._cov_ttl, t._cov_cache, t._cov_inflight = 3.0, {}, {"k"}
    t._cov_lock, t._reads = threading.Lock(), None
    assert t.coverage_fresh("k") == (None, None) and Stub.calls == 0
    res = Resolver([RamTier(HistoryBuffer())])
    res.set_remote(t)
    assert res.coverage_display("k").hub == HUB_CACHED and Stub.calls == 0
    t._cov_inflight.clear()
    assert t.coverage_fresh("k")[0] == [(1.0, 2.0)] and Stub.calls == 1
    assert t._cov_inflight == set()                    # released after the ask


def test_the_plot_export_blames_the_hub_only_when_it_waits_on_the_hub():
    """A procedure's plot of a long LOCAL window that outlasted the deadline said "Try
    again when the hub answers" on a PC with no hub at all."""
    from ferrodac.ui.app import _loading_text
    text = _loading_text([], True, 60.0, hub=False)
    assert "still loading after 60 s" in text and "hub" not in text
    assert "Try again when the hub answers." in _loading_text([("A", "dev/a")], False,
                                                              60.0, hub=True)


@pytest.mark.ui
def test_the_plot_does_not_jump_at_play_and_pause(qapp):
    """The badge's strip was given back whenever the badge hid — at every play and
    pause too: the data area jumped ~19 px and an autoranged Y axis rescaled each
    time. While playing the strip stays (the badge is back at the pause); LIVE
    gives it back."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import ChartCompleteness
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("lab/p1", types.SimpleNamespace(unit="", name="p1", label="p1"))
    p.resize(640, 300)
    p.show()

    def height():
        qapp.processEvents()
        return p._pi.vb.sceneBoundingRect().height()
    live = height()
    p.set_completeness("complete", 100, "")
    parked = height()
    assert parked < live
    tc = types.SimpleNamespace(mode=Mode.PLAYING)
    cc = ChartCompleteness(types.SimpleNamespace(on_change=None), resolver=lambda: None,
                           reads=lambda: object(), time_context=lambda: tc,
                           panels=lambda: [p])
    cc._checks[id(p)] = object()                       # its badge is shown
    cc.check()                                         # play
    assert p.completeness() is None and height() == parked
    p.set_completeness("loading", 40, "")              # pause
    assert height() == parked
    tc.mode = Mode.LIVE
    cc._checks[id(p)] = object()
    cc.check()
    assert p.completeness() is None and height() == live
    p.close()


# -- a LIVE chart whose X the user holds (1.4.3 user report, 2026-12-17) ------------------

def _live_check(keys, now):
    """ChartCompleteness over fakes in LIVE: one chart of `keys` (this PC's), drawn
    over [BASE, BASE + 99] (1 Hz) but for a hole in [BASE + 40, BASE + 80] while
    `panel.hole`; the feed counts its curves only while the chart's X is held
    (ChartFeed.checked_keys) and records the re-reads and retries asked of it."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import ChartCompleteness

    class Feed:
        on_change = None
        generation = 0

        def __init__(self):
            self.rereads, self.retries = [], []

        def clock(self):
            return now[0]

        def checked_keys(self, p):                     # LIVE: only a held chart's
            return list(keys) if p.held is not None else []

        def asked_until(self, p):
            return BASE + 99.0                         # the live edge at the gesture

        def wanted_view(self, p):
            return p.held

        def read_state(self, p, k):
            return {"inflight": [], "due": False, "served": [(BASE, BASE + 99.0)],
                    "failed": [], "retrying": [], "settled": 1.0}

        def reread(self, p, k, spans):
            self.rereads.append((k, list(spans)))
            p.hole = False                             # the re-read draws it
            return True

        def retry(self, p):
            self.retries.append(p)
            return 0

    class Panel:
        def __init__(self):
            self.held, self.hole = None, False         # X on autorange: following
            self.badge, self.calls = None, []

        def set_window_curve(self, *a, **k):
            pass

        def held_x_range(self):
            return self.held

        def x_view(self):
            return self.held or (BASE + 99.0 - 600.0, BASE + 99.0)

        def drawn_x(self, k, a, b):
            x = BASE + np.arange(0.0, 200.0)           # the tail past the edge too
            if self.hole:
                x = x[(x < BASE + 40.0) | (x > BASE + 80.0)]
            return x[(x >= a) & (x <= b)]

        def curve_keys(self):
            return list(keys)

        def curve_name(self, k):
            return k

        def set_completeness(self, state, pct=None, tip="", label=None,
                             keep_room=False):
            self.badge = state
            self.calls.append((state, keep_room))

    feed, panel = Feed(), Panel()
    st = _store_with(keys[0], BASE + np.arange(0, 100.0))
    tc = types.SimpleNamespace(mode=Mode.LIVE)
    cc = ChartCompleteness(feed, resolver=lambda: Resolver([st]),
                           reads=lambda: _SyncReads(), time_context=lambda: tc,
                           panels=lambda: [panel])
    return cc, feed, panel, tc


def test_a_live_chart_is_checked_while_the_user_holds_its_x_and_only_then():
    """LIVE used to hide every badge (nothing to load): a chart zoomed or panned into
    its history — its reads re-queried under the live tail — said nothing. Now a
    held LIVE chart is checked as a parked one: Complete, the summary counts it; a
    missing stretch is read again through the feed (ChartFeed.reread: the LIVE
    detail); the retry asks the feed. A chart following the live edge shows none,
    and once X follows again the badge hides AND gives the strip back (LIVE no
    badge comes back soon; only playing keeps it, for the pause)."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import COMPLETE
    now = [5.0]
    cc, feed, panel, tc = _live_check(["lab/a"], now)
    cc.check()
    assert panel.badge is None and cc.state(panel) is None and cc.summary() is None
    panel.held = (BASE, BASE + 120.0)                  # a zoom out: X held
    panel.hole = True                                  # a stretch not drawn yet
    cc.check()                                         # the map is asked ...
    cc.check()                                         # ... the hole re-read (LIVE)
    assert feed.rereads == [("lab/a", [(BASE + 39.0, BASE + 81.0)])]
    cc.check()
    assert panel.badge == COMPLETE, cc.state(panel)
    assert cc.summary() == (COMPLETE, 100, 0, 0)
    chk = cc.state(panel)
    assert chk.expected == 99.0                        # ends at the gesture's edge:
    #                                                    the tail past it is new data
    cc.retry(panel)                                    # the badge's retry: the feed's
    assert feed.retries == [panel]
    tc.mode = Mode.PLAYING                             # (playing keeps the strip)
    cc.check()
    assert panel.calls[-1] == (None, True)
    tc.mode = Mode.LIVE
    cc.check()
    assert panel.badge == COMPLETE
    panel.held = None                                  # 'A': X follows the edge again
    cc.check()
    assert panel.calls[-1] == (None, False)            # hidden, the strip given back
    assert cc.state(panel) is None and cc.summary() is None
    n = len(feed.retries)
    cc.retry()                                         # nothing incomplete to retry
    assert len(feed.retries) == n


class _LivePanel:
    """A chart for ChartFeed in LIVE (Qt-free): curves `keys` (default `dev/a`,
    stored, and `derived/x`, a processor's), its X held at `held` (None: on
    autorange)."""

    def __init__(self, keys=("dev/a", "derived/x")):
        self._query_owned = set()
        self.plot = types.SimpleNamespace(width=lambda: 800)
        self.held = None
        self.keys = list(keys)
        self.drawn = []                                # (key, n, keep_newer, span)

    def curve_keys(self):
        return list(self.keys)

    def feed(self, readings):                          # the live tail (not used)
        pass

    def held_x_range(self):
        return self.held

    def set_query_owned(self, keys):
        self._query_owned = {k for k in keys if k in self.curve_keys()}

    def set_window_curve(self, key, x, y, keep_newer=False, span=None, keep=()):
        self.drawn.append((key, len(x), keep_newer, span))


class _DisplayReads:
    """ReadService.query_display / call, queued: the test lands them by hand."""

    def __init__(self):
        self.asked = []                                # (series, t0, t1, key, kw)
        self._cbs = []

    def query_display(self, series, t0, t1, mp, *, key=None, on_result=None,
                      on_error=None, **kw):
        self.asked.append((series, t0, t1, key, kw))
        self._cbs.append((series, t0, t1, mp, on_result, on_error))

    def call(self, fn, *, key, on_result=None, on_error=None):
        pass

    def land(self, resolver, fail=False):
        cbs, self._cbs = self._cbs, []
        for series, t0, t1, mp, ok, err in cbs:
            if fail:
                err(OSError("a damaged chunk"))
            else:
                ok(resolver.query(series, t0, t1, mp))


def test_the_feed_counts_a_held_live_chart_and_reads_it_again_the_live_way():
    """ChartFeed's side (I-16): LIVE, the curves a held chart's check counts are the
    stored ones its gesture re-queried (none while it follows the live edge, none
    playing; PARKED the owned ones, as before); its wanted view is the view it
    shows (the reads stop at the live edge, the view does not — the check compares
    them), its "now" the live edge at the gesture. A re-read of a missing stretch
    and the retry of a failed read go through the LIVE detail: un-owned, under the
    tail (keep_newer), clipped to the live edge, no parked bracket — never the
    owned window."""
    from ferrodac.store import TimeContext
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartfeed import ChartFeed
    st = _store_with("dev/a", BASE + np.arange(0, 300.0))
    res = Resolver([st])
    clock = [BASE + 300.0]
    tc = TimeContext(width=100.0, now_fn=lambda: clock[0])
    panel, reads = _LivePanel(), _DisplayReads()
    replay = types.SimpleNamespace(playback=types.SimpleNamespace(
        _is_trace=lambda k: False))
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: res, reads=lambda: reads,
                   time_context=lambda: tc, replay=lambda: replay)
    cf._is_derived = lambda k: k.startswith("derived/")
    assert tc.mode is Mode.LIVE
    assert cf.checked_keys(panel) == [] and not cf.live_held(panel)   # following
    panel.held = (BASE + 120.0, BASE + 400.0)        # a zoom across the live edge
    assert cf.checked_keys(panel) == []              # no gesture's reads yet
    cf.on_chart_zoom(panel, BASE + 120.0, BASE + 400.0)
    assert cf.live_held(panel) and cf.checked_keys(panel) == ["dev/a"]
    assert cf.wanted_view(panel) == (BASE + 120.0, BASE + 400.0)
    assert cf.asked_until(panel) == BASE + 300.0     # the live edge at the gesture
    assert [a[:3] for a in reads.asked] == [("dev/a", BASE + 120.0, BASE + 300.0)]
    reads.land(res)
    assert panel.drawn[-1][2] is True and panel._query_owned == set()   # under the tail
    # a re-read of a missing stretch: the LIVE detail, the live edge where it is now
    clock[0] = BASE + 330.0
    tc.tick_live()
    reads.asked.clear()
    assert cf.reread(panel, "dev/a", [(BASE + 150.0, BASE + 160.0)])
    (series, t0, t1, key, kw), = reads.asked
    assert (series, t0, t1) == ("dev/a", BASE + 120.0, BASE + 330.0)
    assert key == ("chart-zoom", id(panel), "dev/a") and "bracket" not in kw
    assert not cf.reread(panel, "derived/x", [(BASE + 150.0, BASE + 160.0)])
    # a failed read (no retry timer here: failed at once), retried through the same
    reads.land(res, fail=True)
    assert cf.read_state(panel, "dev/a")["failed"]
    reads.asked.clear()
    assert cf.retry(panel) == 1
    (series, t0, t1, key, kw), = reads.asked
    assert key[0] == "chart-zoom" and (t0, t1) == (BASE + 120.0, BASE + 330.0)
    reads.land(res)
    assert not cf.read_state(panel, "dev/a")["failed"]
    assert panel.drawn[-1][2] is True and panel._query_owned == set()
    assert cf.asked_until(panel) == BASE + 300.0     # a re-read moves no edge
    # X back on autorange: nothing counted, nothing read again
    panel.held = None
    assert cf.checked_keys(panel) == [] and cf.retry(panel) == 0
    assert not cf.reread(panel, "dev/a", [(BASE + 150.0, BASE + 160.0)])
    # playing: nothing; parked: the owned curves, as before
    panel.held = (BASE + 120.0, BASE + 200.0)
    tc.park(BASE + 250.0)
    cf.reconcile(force=True)
    assert tc.mode is Mode.PARKED and cf.checked_keys(panel) == cf.owned_keys(panel)
    assert cf.checked_keys(panel) == ["dev/a"]
    tc.play()
    assert tc.mode is Mode.PLAYING and cf.checked_keys(panel) == []
    assert cf.retry(panel) == 0
    assert not cf.reread(panel, "dev/a", [(BASE + 150.0, BASE + 160.0)])


def test_a_held_live_chart_s_curves_are_named_by_its_gesture_not_on_every_check():
    """Review of the live-zoom badge (2026-12-17): LIVE, checked_keys ran the stored-
    curve rule (_stored_keys) on every check — every 500 ms tick, every read state
    change, every drag frame — and that rule asks the store under its lock on the
    GUI thread (Resolver.knows → ZarrStore.has; source_dtype behind _is_trace) for
    every curve no RAM tier holds; and a hub disconnect dropped the hub-only curves
    from the check (badge, summary and strip gone: the plot jumped), where a parked
    chart keeps its owned curves. Now the gesture names them, as a navigation names
    a parked chart's (_query_owned): a set lookup per check, the hub going away
    changes nothing; a curve routed onto the held chart is counted too (a
    processor's is not), one removed is not; a navigation forgets them."""
    from ferrodac.store import TimeContext
    from ferrodac.ui.chartfeed import ChartFeed
    st = _store_with("dev/a", BASE + np.arange(0, 300.0))
    st.add_source("dev/b", name="dev/b")
    t = BASE + np.arange(0, 300.0)
    st.append("dev/b", t, np.ones_like(t), epoch="e0")
    st.finalize_rollups("dev/b")
    res = Resolver([st])
    res.set_remote(_Hub({"hub/c": [(BASE, BASE + 300.0)]}))
    asked = []                                         # the store lookups
    real_knows = res.knows
    res.knows = lambda k, local_only=False: (asked.append(k),
                                             real_knows(k, local_only))[1]
    clock = [BASE + 300.0]
    tc = TimeContext(width=100.0, now_fn=lambda: clock[0])
    panel, reads = _LivePanel(["dev/a", "hub/c", "derived/x"]), _DisplayReads()
    replay = types.SimpleNamespace(playback=types.SimpleNamespace(
        _is_trace=lambda k: (asked.append(k), False)[1]))
    cf = ChartFeed(panels=lambda: [panel], resolver=lambda: res, reads=lambda: reads,
                   time_context=lambda: tc, replay=lambda: replay)
    cf._is_derived = lambda k: k.startswith("derived/")
    panel.held = (BASE + 120.0, BASE + 400.0)
    cf.on_chart_zoom(panel, BASE + 120.0, BASE + 400.0)
    assert asked                                       # the gesture looked them up
    assert cf.checked_keys(panel) == ["dev/a", "hub/c"]
    asked.clear()
    for _ in range(100):                               # ticks, changes, drag frames
        assert cf.checked_keys(panel) == ["dev/a", "hub/c"]
    assert asked == []                                 # no store lookup per check
    res.clear_remote()                                 # the hub is disconnected:
    assert cf.checked_keys(panel) == ["dev/a", "hub/c"]   # the chart keeps its check
    panel.keys.append("dev/b")                         # a route onto the held chart
    cf.backfill_route("dev/b", panel)
    panel.keys.append("derived/y")                     # a processor's: never stored
    cf.backfill_route("derived/y", panel)
    assert cf.checked_keys(panel) == ["dev/a", "hub/c", "dev/b"]
    panel.keys.remove("hub/c")                         # a curve removed
    assert cf.checked_keys(panel) == ["dev/a", "dev/b"]
    cf.reconcile(force=True)                           # a navigation: a new display
    assert cf.checked_keys(panel) == []                # (no gesture in it yet)
    cf.backfill_route("dev/b", panel)                  # a route onto it: not held
    assert cf.checked_keys(panel) == []


@pytest.mark.ui
def test_a_play_that_runs_into_the_live_edge_gives_the_strip_back(qapp):
    """Playing keeps the badge's strip (the badge is back at the pause, the plot does
    not jump). A play that ran into the live edge went LIVE with the strip still
    reserved under every chart that had a badge: the hide had been done, a later
    plain hide did nothing. Now the LIVE pass gives it back."""
    from ferrodac.store.replay import Mode
    from ferrodac.ui.chartcomplete import ChartCompleteness
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("lab/p1", types.SimpleNamespace(unit="", name="p1", label="p1"))
    p.resize(640, 300)
    p.show()

    def height():
        qapp.processEvents()
        return p._pi.vb.sceneBoundingRect().height()
    live = height()
    tc = types.SimpleNamespace(mode=Mode.PLAYING)
    cc = ChartCompleteness(types.SimpleNamespace(on_change=None), resolver=lambda: None,
                           reads=lambda: object(), time_context=lambda: tc,
                           panels=lambda: [p])
    p.set_completeness("complete", 100, "")           # shown while parked
    cc._checks[id(p)] = object()
    parked = height()
    assert parked < live
    cc.check()                                         # play: the strip stays
    assert p.completeness() is None and height() == parked
    tc.mode = Mode.LIVE                                # the play reached now
    cc.check()                                         # X follows: no badge, no strip
    assert p.completeness() is None and height() == live
    p.close()


def _pump(qapp, cond, secs=10.0):
    """Run the Qt event loop (the app's timers, the read pool's deliveries) until
    cond() holds, at most `secs`."""
    import time as _t
    end = _t.monotonic() + secs
    while _t.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        _t.sleep(0.005)
    qapp.processEvents()
    return cond()


@pytest.mark.ui
def test_a_live_chart_zoomed_out_over_stored_data_is_checked_on_the_main_window(
        qapp, make_window, tmp_path, monkeypatch):
    """The user's report (1.4.3): LIVE, a chart zoomed out over this PC's stored
    history re-queried it under the live tail (I-13 (2)) but showed no badge — only
    the hatched loading bands, no "Loading NN %", no "✓ Complete" — because the
    check ran only PARKED. Now on the real MainWindow: the zoom holds X, the badge
    says Loading and then ✓ Complete, as does the status bar; the tail keeps
    appending (the engine records it) and it stays Complete; 'A' puts X back on
    autorange, the badge hides and the strip is given back. A read that fails its
    retries says "⚠ Incomplete — retry" in LIVE, and the click reads it again
    through the LIVE path (un-owned, under the tail), never the parked window."""
    import time as _t
    from ferrodac.core.reading import Reading
    from ferrodac.store.replay import Mode
    from ferrodac.ui import chartfeed as cf_mod
    from ferrodac.ui.chartcomplete import COMPLETE, INCOMPLETE, LOADING
    monkeypatch.setattr(cf_mod, "_RETRY_MS", (20, 40, 80))   # the backoff, quick
    # a PC with no hub set up (the session's settings are shared by its tests: an
    # address another left behind made this one "a hub, not attached": Incomplete)
    from ferrodac.ui.app import MainWindow
    monkeypatch.setattr(MainWindow, "_hub_configured", lambda self: False)
    key = "lab/p1"
    app_dir = tmp_path / "app"
    now = _t.time()
    hist = now - 7200.0 + np.arange(0.0, 7000.0)       # 2 h at 1 Hz, until 200 s ago
    st = ZarrStore(str(app_dir / "store.zarr"))
    st.add_source(key, name="p1", unit="mbar")
    st.append(key, hist, 1e-6 * (2.0 + np.sin(hist / 300.0)), epoch="e0")
    st.finalize_rollups(key)
    del st
    w = make_window(app_dir=app_dir)
    try:
        tc, feed, cc = w.time_context, w.chart_feed, w.chart_complete
        assert tc.mode is Mode.LIVE
        w.dashboard.import_layout({"panels": [{"id": "c1", "kind": "chart",
                                               "title": "C"}],
                                   "routes": {key: ["c1"]}})
        w.dashboard.refresh_ports()                    # the store's port: warmed
        c1 = w.dashboard.panel("c1")
        assert _pump(qapp, lambda: list(c1.curve_keys()) == [key]), c1.curve_keys()
        c1.resize(800, 300)
        c1.show()
        _pump(qapp, lambda: False, 0.7)                # a live tick or two
        assert cc.state(c1) is None and c1.completeness() is None   # following
        assert w._chart_data_status.isHidden()
        vb = c1._pi.vb
        h_live = vb.sceneBoundingRect().height()
        # zoom out over the stored history (a rubber band: setRange, then the
        # manual-range signal, as ViewBox.showAxRect does) — X held
        lo, hi = now - 7500.0, now + 60.0
        vb.setXRange(lo, hi, padding=0)
        vb.sigRangeChangedManually.emit(vb.state["mouseEnabled"])
        assert c1.held_x_range() is not None and feed.wanted_view(c1) == (lo, hi)
        seen = []
        assert _pump(qapp, lambda: (seen.append(c1.completeness()) or True)
                     and cc.state(c1) is not None and cc.state(c1).state == COMPLETE,
                     15.0), cc.state(c1)
        assert any(s and s[0] == LOADING for s in seen), seen   # Loading first
        assert c1.completeness_text() == "✓ Complete"
        assert cc.summary() == (COMPLETE, 100, 0, 0)
        assert not w._chart_data_status.isHidden()
        assert w._chart_data_status.text() == "✓ All chart curves loaded"
        assert c1._query_owned == set()                # LIVE: under the tail
        assert feed.asked_until(c1) <= tc.head and feed.asked_until(c1) > now - 5.0
        assert len(c1.drawn_x(key, hist[0], hist[-1])) > 200   # the history drawn
        # the tail keeps appending (the engine records it too): it stays complete
        t_end = _t.time() + 2.0
        while _t.time() < t_end:
            w.engine.publish(Reading("lab", "p1", _t.time(), 3e-6))
            _pump(qapp, lambda: False, 0.05)
            assert cc.state(c1).state == COMPLETE, cc.state(c1)
        assert len(c1.drawn_x(key, feed.asked_until(c1), _t.time())) > 10
        assert c1.held_x_range() == (lo, hi)
        # 'A': X back on autorange — the badge hides and the strip is given back
        c1._pi.autoBtn.clicked.emit(c1._pi.autoBtn)    # the user clicks it
        assert _pump(qapp, lambda: c1.completeness() is None, 2.0)
        assert cc.state(c1) is None and cc.summary() is None
        assert w._chart_data_status.isHidden()
        assert _pump(qapp, lambda: vb.sceneBoundingRect().height() == h_live, 2.0)
        # a read that fails its retries: "⚠ Incomplete — retry" in LIVE ...
        real = w.resolver.query_display
        down = [True]
        asked = []

        def query_display(series, t0, t1, *a, **kw):
            asked.append((series, t0, t1))
            if down[0]:
                raise OSError("a damaged chunk")
            return real(series, t0, t1, *a, **kw)
        monkeypatch.setattr(w.resolver, "query_display", query_display)
        lo2, hi2 = now - 6000.0, now - 3000.0          # into the past, held
        vb.setXRange(lo2, hi2, padding=0)
        vb.sigRangeChangedManually.emit(vb.state["mouseEnabled"])
        assert _pump(qapp, lambda: cc.state(c1) is not None
                     and cc.state(c1).state == INCOMPLETE, 15.0), cc.state(c1)
        assert c1.completeness_text() == "⚠ Incomplete — retry"
        assert cc.summary()[0] == INCOMPLETE and cc.summary()[2] == 1
        assert w._chart_data_status.text() == "⚠ 1 chart incomplete — click to retry"
        # ... and the click reads it again through the LIVE path
        down[0] = False
        asked.clear()
        windows = []
        orig_win = feed._query_window_curve
        monkeypatch.setattr(feed, "_query_window_curve",
                            lambda *a, **k: (windows.append((a, k)), orig_win(*a, **k)))
        zooms = []
        orig_zoom = feed._query_zoom_curve
        monkeypatch.setattr(feed, "_query_zoom_curve",
                            lambda *a, **k: (zooms.append((a, k)), orig_zoom(*a, **k)))
        c1._done_btn.click()
        assert _pump(qapp, lambda: cc.state(c1).state == COMPLETE, 15.0), cc.state(c1)
        assert zooms and all(k.get("owned") is False for _a, k in zooms)
        assert all(a[2] == lo2 and a[3] == hi2 for a, _k in zooms)   # the held view
        assert all(not (a[5] if len(a) > 5 else k.get("owned")) for a, k in windows)
        assert c1._query_owned == set() and tc.mode is Mode.LIVE
        assert (key, lo2, hi2) in asked
        assert w._chart_data_status.text() == "✓ All chart curves loaded"
    finally:
        w.close()
