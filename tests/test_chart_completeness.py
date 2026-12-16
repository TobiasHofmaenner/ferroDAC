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
    """A hub tier: coverage, coverage_known (raises while `unknown`)."""

    def __init__(self, cov, unknown=False):
        self.cov, self.unknown = cov, unknown

    def coverage(self, series):
        return [] if self.unknown else list(self.cov.get(series, []))

    def coverage_known(self, series):
        if self.unknown:
            raise RuntimeError("hub coverage not known")
        return list(self.cov.get(series, []))


def _store_with(key, t):
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s"))
    st.add_source(key, name=key)
    st.append(key, t, np.ones_like(t), epoch="e0")
    st.finalize_rollups(key)
    return st


def test_the_coverage_map_is_the_local_store_and_the_hub_never_the_prefetch_cache():
    from ferrodac.core.history import HistoryBuffer
    from ferrodac.store import PrefetchCache
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([RamTier(HistoryBuffer()), st])
    cache = PrefetchCache()
    cache.add_scalar("hub/b", np.array([BASE + 500.0]), np.array([1.0]),
                     BASE, BASE + 1000.0)              # fetched 1000 s, one sample
    res.set_prefetch(cache)
    res.set_remote(_Hub({"hub/b": [(BASE + 400.0, BASE + 600.0)],
                         "lab/a": [(BASE + 200.0, BASE + 300.0)]}))
    cov, known = res.coverage_display("hub/b")
    assert known and cov == [(BASE + 400.0, BASE + 600.0)]   # not the fetched range
    cov, known = res.coverage_display("lab/a")
    assert known and cov == [(BASE, BASE + 99.0), (BASE + 200.0, BASE + 300.0)]


def test_an_unknown_hub_coverage_is_not_known_for_a_series_only_the_hub_holds():
    st = _store_with("lab/a", BASE + np.arange(0, 100.0))
    res = Resolver([st])
    res.set_remote(_Hub({}, unknown=True))
    assert res.coverage_display("hub/b") == ([], False)
    # a locally held series reads the hub's unknown coverage as none, as the
    # display read does (an acquisition PC with its hub down is complete)
    assert res.coverage_display("lab/a") == ([(BASE, BASE + 99.0)], True)
    assert res.holds_locally("lab/a") and not res.holds_locally("hub/b")


# -- the badge and the status bar --------------------------------------------------------

@pytest.mark.ui
def test_the_badge_sits_in_the_plot_s_bottom_right_corner_and_only_incomplete_clicks(qapp):
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    p.add_source("lab/p1", types.SimpleNamespace(unit="", name="p1", label="p1"))
    p.resize(600, 300)
    p.show()
    qapp.processEvents()
    clicks = []
    p.on_completeness_retry = lambda: clicks.append(1)
    assert p.completeness() is None and p.completeness_text() == ""
    p.set_completeness("loading", 73, "tip")
    assert p.completeness_text() == "Loading 73 %" and p.completeness() == ("loading", 73)
    assert p._done_btn.toolTip() == "tip"
    p._done_btn.click()
    p.set_completeness("complete", 100)
    assert p.completeness_text() == "✓"
    p._done_btn.click()
    assert clicks == []                                # only "Incomplete — retry" acts
    p.set_completeness("incomplete", 40)
    assert p.completeness_text() == "⚠ Incomplete — retry"
    p._done_btn.click()
    assert clicks == [1]
    qapp.processEvents()
    area = p.plot.mapFromScene(p._pi.vb.sceneBoundingRect()).boundingRect()
    g = p._done_btn.geometry()
    assert area.contains(g) and g.right() > area.center().x() \
        and g.bottom() > area.center().y()             # bottom-right, inside the plot
    p.set_load_state("lab/p1", "failed")               # the load label keeps clear of it
    qapp.processEvents()
    assert p._load_lbl.geometry().right() < g.left()
    p.set_completeness(None)
    assert p.completeness() is None and not p._done_btn.isVisible()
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
    assert "could not be read from the hub" in msg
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
    assert "did not say which data it holds" in str(ei.value)
    # a series this PC holds: the local data is exported, the gap in what is known
    # is a manifest warning, as before
    man = export_window(str(tmp_path / "y"), {"lab/a": {"name": "Chamber"}}, reader,
                        BASE, BASE + 100.0)
    assert man["sources"][0]["samples"] == 100
    assert any("hub coverage unavailable" in w for w in man["warnings"])
    with open(tmp_path / "y" / "manifest.json", encoding="utf-8") as fh:
        assert json.load(fh)["warnings"] == man["warnings"]
