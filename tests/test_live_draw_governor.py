"""Live redraw policy (UC-15): a dashboard-wide closed-loop governor decides whether a
chart draws a live batch at once or coalesces it to its ~10 Hz trailing timer.

The per-chart point threshold (_LIVE_FLUSH_MAX) equals one full CurveBuffer, so it
never throttled a single-curve chart: eight such charts at ~110k points each spent
~39 ms of every 50 ms drain on redraws. The governor watches the engine's drain-timer
period (an EWMA, Engine.period_ms): it throttles every chart while the period runs
above 75 ms and lets them draw per value again once it is back under 60 ms and at
least 2 s have passed. Below that load the per-value updates of b0cd179 stay."""
import time
import types

import numpy as np
import pytest

pytest.importorskip("qtpy")


def _src(name, unit="mbar"):
    return types.SimpleNamespace(name=name, label=name, unit=unit, dtype="float")


def _reading(key, t, v):
    return types.SimpleNamespace(key=key, value=v, status=0, t=t)


class _StubGovernor:
    def __init__(self, allow):
        self.allow = allow
        self.calls = 0

    def immediate(self):
        self.calls += 1
        return self.allow


def _chart_with_full_buffer(qapp, key="g/p"):
    """A single-curve chart whose buffer already holds one full CurveBuffer (the
    cap, 120k points): the case the per-chart threshold never throttled."""
    from ferrodac.ui.panels import ChartPanel
    p = ChartPanel()
    assert p.add_source(key, _src("pressure"))
    buf = p._buf[key]
    n = buf.cap
    x = 1_000.0 + np.arange(n, dtype="f8")
    buf.append(x, np.full(n, 1e-6))
    assert len(buf) == n
    return p, float(x[-1])


def test_governor_hysteresis_and_dwell():
    from ferrodac.ui.panels import LiveDrawGovernor
    period = [50.0]
    now = [100.0]
    g = LiveDrawGovernor(lambda: period[0], enter_ms=75, leave_ms=60, min_dwell_s=2,
                         now_fn=lambda: now[0])
    assert g.immediate() is True                 # 50 ms: the timer keeps up
    period[0], now[0] = 80.0, now[0] + 0.1
    assert g.immediate() is False                # 80 ms > 75: overloaded → throttle
    period[0], now[0] = 70.0, now[0] + 0.5
    assert g.immediate() is False                # inside the 60..75 band: hold
    period[0], now[0] = 55.0, now[0] + 0.5
    assert g.immediate() is False                # under 60 but 1.0 s into the dwell
    now[0] += 1.5
    assert g.immediate() is True                 # dwell served (2.5 s) → live again


def test_governor_holds_its_state_without_a_measurement():
    from ferrodac.ui.panels import LiveDrawGovernor
    period = [None]
    now = [0.0]
    g = LiveDrawGovernor(lambda: period[0], now_fn=lambda: now[0])
    assert g.immediate() is True                 # no signal yet → draw per value
    period[0] = 90.0
    assert g.immediate() is False
    period[0], now[0] = None, 10.0
    assert g.immediate() is False                # a missing reading changes nothing


@pytest.mark.ui
def test_feed_defers_to_timer_when_throttled(qapp):
    p, last = _chart_with_full_buffer(qapp)
    p.governor = _StubGovernor(False)
    curve = p._curves["g/p"]
    before = curve.getData()[0]
    p.feed([_reading("g/p", last + 1.0, 2e-6)])
    after = curve.getData()[0]
    assert p.governor.calls == 1
    assert (before is None and after is None) or np.array_equal(before, after)
    assert p._flush_timer.isActive()             # the trailing ~10 Hz redraw holds it
    p.flush_pending_draws()                      # an export still draws what is held
    assert curve.getData()[0][-1] == last + 1.0


@pytest.mark.ui
def test_single_curve_at_cap_draws_immediately_when_not_overloaded(qapp):
    p, last = _chart_with_full_buffer(qapp)
    p.governor = _StubGovernor(True)
    p.feed([_reading("g/p", last + 1.0, 2e-6)])
    assert p.governor.calls == 1
    assert p._curves["g/p"].getData()[0][-1] == last + 1.0   # drawn inside feed
    assert not p._flush_timer.isActive()


@pytest.mark.ui
def test_dashboard_shares_one_governor_reading_the_engine(qapp):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    try:
        dash = Dashboard(WorkspaceArea(), engine, DeviceManager([], engine=engine,
                                                                registry=None))
        a = dash.panel(dash.add_panel("chart"))
        b = dash.panel(dash.add_panel("chart"))
        assert a.governor is not None and a.governor is b.governor
        engine._period_ms = 500.0                # the GUI thread can't keep up
        assert a.governor.immediate() is False
    finally:
        engine.shutdown()


@pytest.mark.ui
def test_engine_reports_drain_period(qapp):
    from ferrodac.core.engine import Engine
    engine = Engine(drain_ms=20)
    try:
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.002)
        period = engine.stats()["period_ms"]
        assert 15 <= period <= 200
        assert engine.period_ms == pytest.approx(period, abs=0.01)
    finally:
        engine.shutdown()
