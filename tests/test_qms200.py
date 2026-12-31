"""Pfeiffer Prisma QMS 200 driver: protocol and numerics.

Protocol: probing, scan configuration with read-back, the CRU ,2 -> MBH -> MDB
sweep drain (stray frames, NAK resync, stall), queued control writes, connect /
disconnect and the throttled reopen, against ``QMSResponder`` behind
``FakePfeifferSerial`` (tests/pfeiffer_fake.py). The driver's clock is a
``faults.FakeClock`` whose sleeps advance it instantly, so the idle back-off and the
stall timeout run in fake time.

Numerics: points per amu, the mass axis, the peak / analog readout, pressure
normalisation and the rolling sweep average, on synthetic arrays.
"""

from types import SimpleNamespace

import numpy as np
import pytest

from faults import fake_clock
from pfeiffer_fake import (QMS_BASELINE, QMS_PEAKS, FakePfeifferSerial, FakePort,
                           QMSResponder)
from port_looks import others_kept_away
from winserial_fake import access_denied

import ferrodac.devices.qms200 as mod
from ferrodac.core.serial_arbiter import PORTS_IN_USE, is_claimed, release, try_claim
from ferrodac.core.trace import Trace
from ferrodac.devices.qms200 import ProbeResult, QMS200Device, _Link

PORT = "COM9"
N_FULL = 49 * 32 + 1          # 1-50 u at MST 1 (32 points/amu): 1569 points


def _dev(**options) -> QMS200Device:
    dev = QMS200Device(ProbeResult(PORT, 19200, 4))
    for key, value in options.items():
        dev.set_option(key, value)
    return dev


@pytest.fixture
def clock(monkeypatch):
    """The driver's monotonic clock, frozen; its time.sleep advances it instantly."""
    clk = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clk.advance)
    return clk


@pytest.fixture
def qms(monkeypatch, clock):
    """A QMS 200 behind a patched _open_serial. Devices appended to ``devices`` are
    disconnected at teardown so the shared port registry is left clean."""
    resp = QMSResponder()
    fake = FakePfeifferSerial(resp, clock=clock)
    port = FakePort(fake)
    monkeypatch.setattr(mod, "_open_serial", port)
    monkeypatch.setattr(QMS200Device, "_cache", {})
    env = SimpleNamespace(resp=resp, fake=fake, port=port, clock=clock, devices=[])
    yield env
    for dev in env.devices:
        dev.disconnect()


def _rig(clock, **resp_kwargs):
    """A device mid-acquisition, the way the poll thread sees it: a link on a fresh
    fake, _streaming set, and resolution 1 pending (the first _read programs the
    scan and reads it back, then sweeps)."""
    resp = QMSResponder(**resp_kwargs)
    fake = FakePfeifferSerial(resp, clock=clock)
    dev = _dev(resolution=1)
    dev._link = _Link(fake, PORT, 19200)
    dev._streaming = True
    return SimpleNamespace(resp=resp, fake=fake, dev=dev)


def _sweep(rig):
    return rig.dev._read(rig.dev._sources[0])


def _assert_clean_spectrum(trace, resp):
    """The per-mass peak spectrum of QMSResponder's default sweep."""
    assert isinstance(trace, Trace)
    np.testing.assert_array_equal(trace.x, np.arange(1.0, 51.0))
    for mass in QMS_PEAKS:              # the exact sample at the integer mass
        assert trace.y[mass - 1] == float(resp.frame((mass - 1) * 32))
    rest = [m - 1 for m in range(1, 51) if m not in QMS_PEAKS]
    np.testing.assert_allclose(trace.y[rest], QMS_BASELINE, rtol=0.01)
    assert trace.y_unit == "A" and (trace.x_lo, trace.x_hi) == (1.0, 50.0)


# -- probing --------------------------------------------------------------------- #

def test_probe_identifies_qms200(qms):
    res = mod.probe_port(PORT)
    assert res == ProbeResult(PORT, 19200, 4)
    assert qms.fake.sent == ["CMO ,1", "SQA"]
    assert qms.fake.raw[0] == b"CMO ,1\r"               # CR-only terminator
    assert not qms.fake.is_open


def test_probe_rejects_unknown_sqa(qms):
    qms.resp.analyzer = 7
    assert mod.probe_port(PORT) is None
    assert qms.port.opens == [(PORT, 19200), (PORT, 9600)]
    assert qms.fake.sent.count("SQA") == 6              # 3 tries at each baud
    assert not qms.fake.is_open


def test_probe_retries_a_missed_first_command(qms):
    qms.fake.drop_next_reply()
    assert mod.probe_port(PORT) == ProbeResult(PORT, 19200, 4)
    assert qms.fake.sent[:3] == ["CMO ,1", "CMO ,1", "SQA"]


def test_probe_falls_back_to_9600(qms):
    qms.port.baud = 9600
    assert mod.probe_port(PORT) == ProbeResult(PORT, 9600, 4)


def test_probe_gives_up_when_the_port_cannot_open(qms):
    qms.port.fail = True
    assert mod.probe_port(PORT) is None
    assert qms.port.opens == [(PORT, 19200)]


# -- scan configuration ------------------------------------------------------------ #

def test_configure_reads_back_clamped_resolution(qms):
    dev = _dev(resolution=0)                            # 64/u requested; unit gives 1
    dev._link = _Link(qms.fake, PORT, 19200)
    dev._configure_scan()
    assert dev._actual_mst == 1
    assert dev._expected_n == N_FULL
    assert (dev._actual_first, dev._actual_last) == (1.0, 50.0)
    sent = qms.fake.sent
    for cmd in ("MST ,0", "MFM ,1", "MWI ,49", "AMO ,1", "ARL ,-11"):
        assert cmd in sent
    assert "ARA ,-9" not in sent                        # auto range: no fixed decade
    assert sent[-5:] == ["MFM", "MWI", "MST", "AMO", "ARA"]   # the read-back


def test_configure_fixed_range_pins_one_decade(qms):
    dev = _dev(range_mode="fixed", fixed_range=-10, range="12-50", speed=9)
    dev._link = _Link(qms.fake, PORT, 19200)
    dev._configure_scan()
    sent = qms.fake.sent
    for cmd in ("AMO ,0", "ARA ,-10", "MFM ,12", "MWI ,38", "MSD ,9"):
        assert cmd in sent
    assert not any(c.startswith("ARL") for c in sent)
    assert (dev._actual_first, dev._actual_last) == (12.0, 50.0)


def test_configure_falls_back_to_sent_values_when_read_back_fails(qms):
    dev = _dev()                                        # resolution 2: 16/u
    dev._link = _Link(qms.fake, PORT, 19200)
    qms.resp.fail_next("MFM", 3)                        # the read-back query only
    qms.resp.fail_next("ARA", 3)                        # detector read-back too
    dev._configure_scan()                               # neither raises
    assert (dev._actual_first, dev._actual_last, dev._actual_mst) == (1.0, 50.0, 2)
    assert dev._expected_n == 49 * 16 + 1


# -- numerics ------------------------------------------------------------------------ #

def test_ppa_and_axis():
    dev = _dev()
    assert dev._ppa(N_FULL) == 32.0
    assert dev._ppa(1) == mod._DEFAULT_PPA              # no density from one point
    x = dev._axis(N_FULL, complete=True)
    assert len(x) == N_FULL and (x[0], x[-1]) == (1.0, 50.0)
    dev._expected_n = N_FULL                            # a partial fills from the left
    np.testing.assert_allclose(dev._axis(100, complete=False),
                               1.0 + np.arange(100) / 32.0)
    dev.set_option("mass_offset", 0.5)
    x = dev._axis(N_FULL, complete=True)
    assert (x[0], x[-1]) == (1.5, 50.5)
    assert dev._axis(3, complete=False)[0] == 1.5


def test_reduce_peak_takes_window_max_and_applies_floor():
    dev = _dev()                                        # readout peak, floor 1e-13
    x = np.linspace(1.0, 50.0, N_FULL)
    y = np.full(N_FULL, -2e-14)                         # noise dipping below zero
    sigma = np.arange(N_FULL, dtype=float)
    i18, i28 = 17 * 32, 27 * 32                         # x == 18.0, 28.0 exactly
    y[i18], y[i18 - 1], y[i18 + 1] = 5e-9, 3e-9, 4e-9
    y[i28 + 2] = 2e-8                                   # off-centre, inside the window
    y[(x >= 39.5) & (x <= 40.5)] = np.nan               # no data at 40 u
    t = dev._reduce(x, y, sigma=sigma)
    np.testing.assert_array_equal(t.x, np.arange(1.0, 51.0))
    assert t.y[17] == 5e-9 and t.sigma[17] == i18
    assert t.y[27] == 2e-8 and t.sigma[27] == i28 + 2
    assert np.isnan(t.y[39]) and np.isnan(t.sigma[39])  # NaN preserved, not floored
    rest = [k for k in range(50) if k not in (17, 27, 39)]
    assert np.all(t.y[rest] == 1e-13)
    assert t.y_unit == "A" and (t.x_lo, t.x_hi) == (1.0, 50.0)


def test_reduce_analog_passes_through_with_floor():
    dev = _dev(readout="analog")
    x = np.linspace(1.0, 50.0, 7)
    y = np.array([1e-9, -1e-12, 0.0, np.nan, 5e-14, 2e-13, 3e-11])
    t = dev._reduce(x, y)
    np.testing.assert_array_equal(t.x, x)
    np.testing.assert_array_equal(
        t.y, [1e-9, 1e-13, 1e-13, np.nan, 1e-13, 2e-13, 3e-11])
    assert t.sigma is None
    dev.set_option("floor", 0.0)                        # "Off": raw values kept
    np.testing.assert_array_equal(dev._reduce(x, y).y, y)


def _synthetic_sweep():
    """A complete 1569-point sweep: 3e-9 A at 18 u, 1e-9 A at 28 u, zero between."""
    y = np.zeros(N_FULL)
    y[17 * 32], y[27 * 32] = 3e-9, 1e-9
    return list(y)


def test_normalize_scales_integral_and_reuses_scale_on_partials():
    dev = _dev()
    pts = _synthetic_sweep()
    raw = dev._make_avg_trace(pts)                      # ref 0 = off
    assert raw.y_unit == "A" and dev._norm_scale is None

    dev.write("ref_pressure", 2e-6)                     # e.g. routed from a gauge
    t = dev._make_avg_trace(pts)
    assert t.y_unit == "mbar"
    assert np.nansum(t.y) == pytest.approx(2e-6, rel=1e-12)   # sums to the reference
    scale = dev._norm_scale
    assert scale == pytest.approx(2e-6 / np.nansum(raw.y))
    np.testing.assert_allclose(t.y, raw.y * scale)

    dev._expected_n = N_FULL
    part = dev._make_trace(pts[:600])                   # a live partial: 1 to ~19.7 u
    ref = dev._reduce(dev._axis(600, complete=False), np.asarray(pts[:600]))
    assert dev._norm_scale == scale                     # reused, not recomputed
    np.testing.assert_allclose(part.y, ref.y * scale)
    assert part.y_unit == "mbar"


def test_rolling_average_mean_and_sigma():
    dev = _dev()
    dev.write("average", "4")
    t = dev._make_avg_trace([1.0] * N_FULL)
    assert t.sigma is None                              # one sweep: no spread yet
    for v in (3.0, 1.0, 3.0):
        t = dev._make_avg_trace([v] * N_FULL)
    np.testing.assert_allclose(t.y, 2.0)
    np.testing.assert_allclose(t.sigma, 0.5)            # std 1.0 / sqrt(4)
    t = dev._make_avg_trace([1.0] * N_FULL)             # keeps only the last 4
    assert len(dev._avg_buf) == 4
    np.testing.assert_allclose(t.y, 2.0)

    dev.set_option("floor", 1e-12)                      # does not move the grid
    dev.set_option("range_mode", "fixed")               # reprograms, same grid
    assert len(dev._avg_buf) == 4 and dev._reconfig_pending

    dev.set_option("range", "1-100")                    # the grid moves: reset
    assert dev._avg_buf == []
    dev._actual_last = 100.0                            # as read back on reprogram
    t = dev._make_avg_trace([5.0] * (99 * 32 + 1))
    np.testing.assert_allclose(t.y, 5.0)
    assert len(t.y) == 100 and t.sigma is None


def test_rolling_average_restarts_when_the_sweep_grid_changes():
    dev = _dev()
    dev.write("average", "8")
    dev._make_avg_trace([1.0] * N_FULL)
    dev._make_avg_trace([3.0] * N_FULL)
    dev._actual_last = 60.0                             # read-back moved the span
    t = dev._make_avg_trace([7.0] * (59 * 32 + 1))
    assert len(dev._avg_buf) == 1
    np.testing.assert_allclose(t.y[:50], 7.0)


def test_option_changes_flag_what_they_move():
    dev = _dev()
    dev._expected_n = N_FULL
    dev.set_option("mass_offset", 0.25)                 # software only
    assert not dev._reconfig_pending and dev._expected_n == N_FULL
    dev.set_option("speed", 8)                          # density may change
    assert dev._reconfig_pending and dev._expected_n is None


def test_smooth_spreads_a_spike_over_the_window_conserving_area():
    dev = _dev()
    y = np.zeros(400)
    y[200] = 6.0
    assert dev._smooth(y, 32.0) is y                    # "Off"
    dev.write("smoothing", "0.2 u")                     # 0.2 u * 32/u: 6 points
    s = dev._smooth(y, 32.0)
    assert np.count_nonzero(s) == 6
    np.testing.assert_allclose(s[s != 0], 1.0)
    assert s.sum() == pytest.approx(6.0)
    np.testing.assert_array_equal(dev._smooth(y[:5], 32.0), y[:5])   # w >= length


def test_smooth_preserves_a_flat_sweep_at_the_edges():
    # The boxcar is edge-normalised: a window truncated by the sweep's end averages
    # only the points it covers, so the first/last masses are not pulled toward 0.
    dev = _dev()
    dev.write("smoothing", "0.5 u")                     # 0.5 u * 32/u: 16 points
    s = dev._smooth(np.ones(500), 32.0)
    assert s.shape == (500,)
    np.testing.assert_allclose(s, 1.0, rtol=1e-12)


def test_smooth_keeps_interior_identical_to_plain_boxcar():
    dev = _dev()
    dev.write("smoothing", "0.5 u")
    w = 16
    y = np.random.default_rng(8).normal(1e-9, 3e-10, 700)
    plain = np.convolve(y, np.ones(w) / w, mode="same")
    s = dev._smooth(y, 32.0)
    np.testing.assert_allclose(s[w:-w], plain[w:-w], rtol=1e-12)


# -- the sweep ------------------------------------------------------------------------ #

def test_read_complete_sweep_end_to_end(clock):
    rig = _rig(clock)
    rig.fake.tick = 0.005                               # line time: partials get due
    partials = []
    rig.dev._emit = partials.append
    trace, status = _sweep(rig)
    assert status == 0
    _assert_clean_spectrum(trace, rig.resp)
    assert rig.resp.sweeps == 1 and rig.resp.read == N_FULL
    sent = rig.fake.sent
    assert sent.index("ARA") < sent.index("CRU ,2")    # programmed, then swept
    assert sent.count("MDB") == N_FULL
    assert partials and all(r.partial and r.status == 0 for r in partials)
    assert all(isinstance(r.value, Trace) for r in partials)

    # The read-back seeded the count; forget it so only the completed sweep can
    # teach it again (no reprogram the second time, so no new seed).
    rig.dev._expected_n = None
    trace2, status2 = _sweep(rig)
    assert status2 == 0 and rig.resp.sweeps == 2
    assert rig.fake.sent.count("ARA") == 1
    assert rig.dev._expected_n == N_FULL                # learned from the sweep
    np.testing.assert_array_equal(trace2.y, trace.y)


def test_completed_sweep_count_overrides_the_read_back_seed(clock):
    """The unit's real count (1568 over 1-50 u at MST 1) is one short of what the
    read-back implies (1569): the complete sweep spans [first, last] over the real
    count, and the next sweep's partials use the learned spacing."""
    n_real = N_FULL - 1
    rig = _rig(clock, points=n_real)
    rig.fake.tick = 0.005                               # line time: partials get due
    rig.dev.set_option("readout", "analog")             # the raw axis, unreduced
    partials = []
    rig.dev._emit = partials.append
    trace, status = _sweep(rig)
    assert status == 0 and rig.resp.read == n_real
    assert rig.dev._expected_n == n_real                # not the 1569 seed
    np.testing.assert_array_equal(trace.x, np.linspace(1.0, 50.0, n_real))
    np.testing.assert_array_equal(trace.y, rig.resp.sweep_values())
    first = partials[0].value.x                         # seeded spacing: 1/32 u
    np.testing.assert_allclose(first, 1.0 + np.arange(len(first)) / 32.0)

    partials.clear()
    _, status = _sweep(rig)
    assert status == 0
    first = partials[0].value.x                         # learned spacing: 49/1567 u
    np.testing.assert_allclose(first, 1.0 + np.arange(len(first)) * 49.0 / (n_real - 1))


def test_stray_mdb_frames_are_skipped(clock):
    clean = _rig(clock)
    stray = _rig(clock, stray_every=7)
    t_clean, _ = _sweep(clean)
    trace, status = _sweep(stray)
    assert status == 0
    assert stray.resp.mdb_answers - N_FULL >= N_FULL // 7   # strays were served
    np.testing.assert_array_equal(trace.y, t_clean.y)
    assert stray.dev._expected_n == N_FULL
    # skipped without a flush: every input reset belongs to a flushed (non-MDB)
    # command, none to an MDB resync
    assert stray.fake.resets == sum(c != "MDB" for c in stray.fake.sent)


@pytest.mark.parametrize("naks", [1, 3])
def test_mdb_nak_resyncs_and_completes(clock, naks):
    clean = _rig(clock)
    rig = _rig(clock, nak_mdb_at=range(100, 100 + naks))
    t_clean, _ = _sweep(clean)
    trace, status = _sweep(rig)
    assert status == 0
    np.testing.assert_array_equal(trace.y, t_clean.y)
    assert rig.resp.read == N_FULL                      # no point lost
    # Whether the host retries the refused MDB in place or resyncs and re-polls
    # the buffer header first: the line was reset beyond the per-command flushes
    # (a resync), and each refused MDB was asked again (the NAK consumed no point)
    # without the host ever reading past what the header reported.
    assert rig.fake.resets > sum(c != "MDB" for c in rig.fake.sent)
    assert rig.resp.mdb_commands == N_FULL + naks


def test_stalled_sweep_reports_incomplete(clock):
    rig = _rig(clock, stall_after=500)
    t0 = clock()
    trace, status = _sweep(rig)
    assert status == 1
    assert np.all(np.isnan(trace.y))
    assert "sweep ended incomplete (500 point(s))" in rig.dev._last_error
    waited = clock() - t0
    assert mod._STALL_TIMEOUT < waited < mod._STALL_TIMEOUT + 2.0   # not the backstop
    assert rig.dev._expected_n == N_FULL                # a stall teaches no length


def test_sweep_stops_when_acquisition_stops(clock):
    rig = _rig(clock)
    rig.resp.after("MDB", 50, lambda: setattr(rig.dev, "_streaming", False))
    trace, status = _sweep(rig)
    assert status == 1 and np.all(np.isnan(trace.y))
    assert rig.resp.read == 50


def test_setting_change_mid_sweep_discards_the_scan(clock):
    rig = _rig(clock)
    _sweep(rig)
    rig.resp.after("MDB", 100, lambda: rig.dev.set_option("speed", 8))
    trace, status = _sweep(rig)
    assert status == 1 and np.all(np.isnan(trace.y))
    assert rig.dev._reconfig_pending                    # reprogrammed next cycle
    trace, status = _sweep(rig)
    assert status == 0 and "MSD ,8" in rig.fake.sent


# -- control writes --------------------------------------------------------------------- #

def test_queued_control_write_precedes_next_sweep(clock):
    rig = _rig(clock)
    rig.dev.write("filament", True)                     # queued, not sent
    assert "FIE ,1" not in rig.fake.sent
    _, status = _sweep(rig)
    sent = rig.fake.sent
    assert sent.index("FIE ,1") < sent.index("CRU ,2")
    assert rig.resp.settings["FIE"] == 1 and status == 0


def test_control_write_mid_sweep_cuts_the_sweep_short(clock):
    rig = _rig(clock)
    rig.resp.after("MDB", 200, lambda: rig.dev.write("filament", True))
    _, status = _sweep(rig)
    assert status == 1                                  # partial sweep discarded
    assert rig.resp.read < N_FULL and "FIE ,1" not in rig.fake.sent
    _, status = _sweep(rig)
    sent = rig.fake.sent
    second_cru = len(sent) - 1 - sent[::-1].index("CRU ,2")
    assert sent.index("FIE ,1") < second_cru
    assert status == 0 and rig.resp.sweeps == 2


def test_control_sinks_map_to_their_commands(clock):
    rig = _rig(clock)
    rig.dev.write("multiplier", True)
    rig.dev.write("detector", "SEM")
    rig.dev.write("sem_voltage", 1249.6)
    rig.dev.write("filament", False)
    for sink, value in (("average", "2"), ("smoothing", "0.1 u"),
                        ("ref_pressure", 1e-6)):
        rig.dev.write(sink, value)                      # software only
    rig.dev._service_writes()
    assert rig.fake.sent[-8:] == ["SEM ,1", "SEM", "SDT ,1", "SDT",   # each ACKed
                                  "SHV ,1250", "SHV", "FIE ,0", "FIE"]  # + read back
    shown = {k: rig.dev._sink_values[k]
             for k in ("multiplier", "detector", "sem_voltage", "filament")}
    assert shown == {"multiplier": True, "detector": "SEM", "sem_voltage": 1250.0,
                     "filament": False}
    assert (rig.dev._avg_n, rig.dev._smooth_amu, rig.dev._ref_pressure) == (2, 0.1, 1e-6)


@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason="STQ-7-N1: a control write that fails "
                   "(NAK x3) drops the link inside _service_writes, then _read "
                   "calls self._link.query('CRU ,2') on None (AttributeError) "
                   "instead of returning an empty frame")
def test_failed_control_write_drops_the_link_and_reports_an_empty_frame(clock):
    rig = _rig(clock)
    rig.resp.fail_next("FIE ,1", 3)
    rig.dev.write("filament", True)
    trace, status = _sweep(rig)
    assert status == 1 and np.all(np.isnan(trace.y))
    assert rig.dev._link is None and "NAK" in rig.dev._last_error


def test_failed_control_write_drops_the_link(clock):
    """What _service_writes itself does with a refused command (the part of the
    path above that works today)."""
    rig = _rig(clock)
    rig.resp.fail_next("FIE ,1", 3)
    rig.dev.write("filament", True)
    rig.dev.write("multiplier", True)
    rig.dev._service_writes()
    assert rig.dev._link is None and "NAK" in rig.dev._last_error
    assert "SEM ,1" not in rig.fake.sent                # stops at the dropped link


# -- lifecycle ------------------------------------------------------------------------ #

def test_connect_reads_identity_and_control_state(qms):
    qms.resp.settings.update(FIE=1, SEM=1, SDT=1, SHV=1250)
    dev = QMS200Device(ProbeResult(PORT, 19200, 4))
    qms.devices.append(dev)
    dev.connect()
    assert PORT in PORTS_IN_USE
    assert dev._firmware == "4"
    assert dev._expected_n == 49 * 16 + 1               # default resolution 2
    assert dev._sink_values["filament"] is True
    assert dev._sink_values["multiplier"] is True
    assert dev._sink_values["detector"] == "SEM"
    assert dev._sink_values["sem_voltage"] == 1250.0


def test_disconnect_turns_filament_off(qms):
    qms.resp.settings["FIE"] = 1
    dev = QMS200Device(ProbeResult(PORT, 19200, 4))
    qms.devices.append(dev)
    dev.connect()
    dev.disconnect()
    assert qms.fake.sent[-1] == "FIE ,0"
    assert qms.resp.settings["FIE"] == 0
    assert dev._link is None and not qms.fake.is_open
    assert PORT not in PORTS_IN_USE


def test_disconnect_releases_the_port_even_if_filament_off_fails(qms):
    dev = QMS200Device(ProbeResult(PORT, 19200, 4))
    qms.devices.append(dev)
    dev.connect()
    qms.resp.fail_next("FIE ,0", 3)
    dev.disconnect()
    assert dev._link is None and PORT not in PORTS_IN_USE


def test_dropped_link_reopens_throttled(qms):
    dev = _dev(resolution=1)
    dev._streaming = True
    src = dev._sources[0]
    assert _sweep(SimpleNamespace(dev=dev))[1] == 0     # no link: reopen + program
    assert qms.port.opens == [(PORT, 19200)]
    assert dev._expected_n == N_FULL

    qms.resp.fail_next("CRU ,2", 3)                     # the sweep start is refused
    trace, status = dev._read(src)
    assert status == 1 and dev._link is None and "NAK" in dev._last_error

    qms.port.fail = True
    qms.clock.advance(3.1)
    assert dev._read(src)[1] == 1                       # reopen tried, port gone
    assert len(qms.port.opens) == 2 and "could not open" in dev._last_error
    qms.port.fail = False
    qms.clock.advance(2.0)
    assert dev._read(src)[1] == 1                       # inside the 3 s throttle
    assert len(qms.port.opens) == 2
    qms.clock.advance(1.5)
    assert dev._read(src)[1] == 0                       # reopened and swept
    assert len(qms.port.opens) == 3


def test_reprogram_failure_drops_the_link(qms):
    dev = _dev()
    dev._link = _Link(qms.fake, PORT, 19200)
    dev._streaming = True
    dev.set_option("range", "1-100")
    qms.resp.fail_next("CMO ,1", 3)
    trace, status = dev._read(dev._sources[0])
    assert status == 1 and dev._link is None
    assert "CRU ,2" not in qms.fake.sent


def test_discover_probes_each_port_once(qms, monkeypatch):
    ports = [SimpleNamespace(device=PORT, serial_number="QMS42", location="1-1.3:1.0")]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    assert mod.list_ports() == [PORT]
    found = QMS200Device.discover()
    assert [d.instance_id for d in found] == [f"qms:{PORT}"]
    assert not others_kept_away(PORT)                   # one digit is no name
    assert found[0].describe().hardware_id == "QMS200:QMS42"
    assert found[0].describe().name == "QMS 200"
    assert len(QMS200Device.discover()) == 1
    assert qms.port.opens == [(PORT, 19200)]            # cached, probed once
    ports.clear()
    assert QMS200Device.discover() == []


def test_discover_holds_a_port_only_while_probing_and_skips_one_claimed_mid_sweep(
        qms, monkeypatch):
    """Each port is claimed for the length of its probe only (both baud rates: nothing
    can open it between them); a port a device claims while the sweep is on another
    one is left alone (B1) and probed on the next pass once it is free again."""
    ports = [SimpleNamespace(device=PORT, serial_number="", location=None),
             SimpleNamespace(device="COM_LATE", serial_number="", location=None)]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    real_probe = mod.probe_port
    seen: list = []
    late: list = []

    def probe(p):
        seen.append((p, is_claimed(p)))
        if not late:                                    # a device starts connecting
            late.append(({PORT, "COM_LATE"} - {p}).pop())
            assert try_claim(late[0])
        return real_probe(p)
    monkeypatch.setattr(mod, "probe_port", probe)
    try:
        assert len(QMS200Device.discover()) == 1
        assert seen == [(seen[0][0], True)] and not is_claimed(seen[0][0])
        assert late[0] not in QMS200Device._cache       # never probed, no verdict
    finally:
        release(late[0])
    assert len(QMS200Device.discover()) == 2
    assert [p for p, _ in seen] == [seen[0][0], late[0]]


def test_a_busy_port_is_not_cached_and_is_found_on_the_next_pass(qms, monkeypatch):
    """An open refused with 'Access is denied' is no verdict (B4: it used to cache the
    port as 'not a QMS' until a restart): the port is probed again next pass."""
    ports = [SimpleNamespace(device=PORT, serial_number="", location=None)]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    qms.port.fail = access_denied(PORT)
    with pytest.raises(Exception, match="Access is denied"):
        mod.probe_port(PORT)                            # a busy open raises, never None
    assert QMS200Device.discover() == []
    assert PORT not in QMS200Device._cache and not is_claimed(PORT)
    qms.port.fail = False
    assert [d.instance_id for d in QMS200Device.discover()] == [f"qms:{PORT}"]


def test_a_connect_that_fails_after_the_open_closes_the_port_and_releases_it(qms):
    """_configure_scan raising used to leave the link open with the port unclaimed: the
    next connect then met its own handle ('Access is denied' on Windows)."""
    qms.resp.fail_next("CMO ,1", 3)                     # the scan setup is refused
    dev = QMS200Device(ProbeResult(PORT, 19200, 4))
    qms.devices.append(dev)
    with pytest.raises(mod.ProtocolError):
        dev.connect()
    assert dev._link is None and not qms.fake.is_open and not is_claimed(PORT)
    dev.connect()                                       # the next try starts clean
    assert dev._link is not None and is_claimed(PORT)
