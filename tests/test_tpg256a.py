"""Pfeiffer TPG 256 A (MaxiGauge) driver against the Pfeiffer fake.

Identification (TID tokens -> gauges), probing (unit / firmware / states, retries,
baud fallback), the read path (status mapping, retry, link drop and the throttled
reopen), the SEN write, gauges plugged in or swapped and the unit changed while it
runs, and discovery. The instrument is ``TPGResponder`` behind ``FakePfeifferSerial``
(tests/pfeiffer_fake.py); the driver's clock is a ``faults.FakeClock`` and its sleeps
advance it instantly.
"""

import math
import threading
from types import SimpleNamespace

import pytest
from qtpy.QtCore import Qt

from faults import fake_clock
from pfeiffer_fake import FakePfeifferSerial, FakePort, TPGResponder
from port_looks import others_kept_away
from winserial_fake import access_denied

import ferrodac.devices.tpg256a as mod
from ferrodac.core import serial_arbiter
from ferrodac.core import reading as rd
from ferrodac.core.device import Status
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK, is_claimed, try_claim
from ferrodac.core.serial_connect import PortBusy
from ferrodac.devices.tpg256a import TPG256ADevice, _gauges_from_idents

PORT = "COM7"


@pytest.fixture
def clock(monkeypatch):
    """The driver's monotonic clock, frozen; its time.sleep advances it instantly."""
    clk = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clk.advance)
    return clk


@pytest.fixture
def tpg(monkeypatch, clock):
    """A MaxiGauge (ch3 empty, ch2 IKR9 off, ch5 PKR on) behind a patched
    _open_serial. Devices built with _device() are disconnected at teardown so the
    shared port registry is left clean."""
    resp = TPGResponder()
    fake = FakePfeifferSerial(resp)
    port = FakePort(fake)
    monkeypatch.setattr(mod, "_open_serial", port)
    monkeypatch.setattr(TPG256ADevice, "_cache", {})
    env = SimpleNamespace(resp=resp, fake=fake, port=port, clock=clock, devices=[])
    yield env
    for dev in env.devices:
        dev.disconnect()


def _device(env, connect=True) -> TPG256ADevice:
    probe = mod.probe_port(PORT)
    assert probe is not None
    dev = TPG256ADevice(probe)
    env.devices.append(dev)
    if connect:
        dev.connect()
    return dev


def _src(dev, sid):
    return next(s for s in dev._sources if s.id == sid)


# -- identification ------------------------------------------------------------ #

def test_gauges_from_idents_maps_types_and_presence():
    g = _gauges_from_idents(["TPR", "IKR9", "noSen", "no Sensor", "", "noIdent",
                             "pkr", "XYZ", "PBR"])   # tokens past six are ignored
    assert [x.channel for x in g] == [1, 2, 3, 4, 5, 6]
    assert [x.present for x in g] == [True, True, False, False, False, True]
    assert [x.label for x in g] == ["Pirani", "Cold cathode", "—", "—", "—",
                                    "Unidentified"]
    assert [x.switchable for x in g] == [False, True, False, False, False, False]

    g = _gauges_from_idents(["pkr", "XYZ", "IMR", "CMR", "PBR", "IKR11"])
    assert [x.label for x in g] == ["FullRange CC", "XYZ", "Pirani/High-p",
                                    "Capacitance", "FullRange BA", "Cold cathode"]
    assert [x.switchable for x in g] == [True, False, True, False, True, True]
    assert all(x.present for x in g)
    assert g[0].ident == "pkr"                        # raw token kept as the ident


# -- probing --------------------------------------------------------------------- #

def test_probe_port_reads_unit_firmware_states(tpg):
    tpg.resp.unit = 1
    res = mod.probe_port(PORT)
    assert (res.port, res.baud) == (PORT, 9600)
    assert res.unit == "Torr"                         # UNI 1
    assert res.firmware == "010300"
    assert res.states == [0, 1, 0, 0, 2, 0]
    assert [g.present for g in res.gauges] == [True, True, False, True, True, True]
    assert tpg.fake.sent == ["TID", "UNI", "PNR", "SEN"]
    assert tpg.fake.raw[0] == mod.ETX                 # clears the device input first
    assert tpg.fake.raw[1] == b"TID\r\n"
    assert not tpg.fake.is_open                       # identifies and closes


def test_probe_port_retries_a_slow_first_answer(tpg):
    tpg.fake.drop_next_reply()                        # the first TID goes unanswered
    res = mod.probe_port(PORT)
    assert res is not None and res.baud == 9600
    assert tpg.fake.sent[:2] == ["TID", "TID"]


def test_probe_port_falls_back_to_19200(tpg):
    tpg.port.baud = 19200                             # nothing parseable at 9600
    res = mod.probe_port(PORT)
    assert res is not None and res.baud == 19200
    assert tpg.port.opens == [(PORT, 9600), (PORT, 19200)]


def test_probe_port_rejects_a_non_maxigauge(tpg):
    tpg.resp.idents = ["TPR", "IKR9", "PKR"]          # not six channels
    assert mod.probe_port(PORT) is None
    assert tpg.port.opens == [(PORT, 9600), (PORT, 19200)]
    assert tpg.fake.sent.count("TID") == 8            # 4 tries at each baud
    assert not tpg.fake.is_open


def test_probe_port_gives_up_when_the_port_cannot_open(tpg):
    tpg.port.fail = True
    assert mod.probe_port(PORT) is None
    assert tpg.port.opens == [(PORT, 9600)]           # no point trying another baud


def test_probe_defaults_when_unit_firmware_states_fail(tpg):
    for m in ("UNI", "PNR", "SEN"):
        tpg.resp.fail_next(m)
    res = mod.probe_port(PORT)
    assert (res.unit, res.firmware, res.states) == ("mbar", "", [])
    dev = TPG256ADevice(res)
    assert dev._sink_values == {"sen2": False, "sen5": False}


def test_device_exposes_present_sources_and_switchable_sinks(tpg):
    tpg.resp.unit = 2
    dev = _device(tpg, connect=False)
    assert [s.id for s in dev._sources] == ["ch1", "ch2", "ch4", "ch5", "ch6"]
    assert [s.name for s in dev._sources] == [
        "CH1 Pirani", "CH2 Cold cathode", "CH4 Capacitance", "CH5 FullRange CC",
        "CH6 Unidentified"]
    assert {s.unit for s in dev._sources} == {"Pa"}
    assert all(s.prefer_log for s in dev._sources)
    assert [s.id for s in dev._sinks] == ["sen2", "sen5"]
    assert dev._sink_values == {"sen2": False, "sen5": True}   # SEN states 1 / 2
    d = dev.describe()
    assert d.primary_source == "ch1"
    assert d.hardware_id == f"TPG256A:{PORT}"         # no USB serial known
    assert dev.instance_id == f"tpg:{PORT}"


def test_connect_claims_the_port_and_disconnect_releases_it(tpg):
    dev = _device(tpg)
    assert PORT in PORTS_IN_USE and dev._link is not None
    dev.disconnect()
    assert PORT not in PORTS_IN_USE
    assert dev._link is None and not tpg.fake.is_open


# -- read path ------------------------------------------------------------------- #

def test_read_returns_value_for_status_0(tpg):
    dev = _device(tpg)
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    tpg.resp.readings[5] = (0, 1.2345e-09)
    assert dev._read(_src(dev, "ch5")) == (1.2345e-09, 0)
    assert tpg.fake.sent[-2:] == ["PR1", "PR5"]


@pytest.mark.parametrize("status, code, text", [
    (1, rd.STATUS_UNDERRANGE, "Underrange"), (2, rd.STATUS_OVERRANGE, "Overrange"),
    (3, rd.STATUS_SENSOR_ERROR, "Sensor error"), (4, rd.STATUS_SENSOR_OFF, "Sensor off"),
    (5, rd.STATUS_NO_SENSOR, "No sensor"), (6, rd.STATUS_IDENT_ERROR, "Ident error"),
])
def test_read_maps_the_gauge_status_to_the_named_condition(tpg, status, code, text):
    # PRx status (manual p.87) -> the shared vocabulary; never 1, which is a failed read
    dev = _device(tpg)
    tpg.resp.readings[1] = (status, 1.0e-10)
    value, got = dev._read(_src(dev, "ch1"))
    assert math.isnan(value) and got == code and rd.status_text(got) == text
    assert dev._link is not None                      # a status is not a link fault


def test_an_underrange_gauge_reads_underrange_not_a_failed_read(tpg):
    # the field case: a 5th gauge below its measuring range answers "1,0.0000E+00"
    dev = _device(tpg)
    tpg.resp.readings[5] = (1, 0.0)
    value, status = dev._read(_src(dev, "ch5"))
    assert math.isnan(value) and status == rd.STATUS_UNDERRANGE != rd.STATUS_FAILED
    assert rd.status_text(status) == "Underrange"
    tpg.resp.readings[5] = (0, 2.5e-10)               # back in range: a value again
    assert dev._read(_src(dev, "ch5")) == (2.5e-10, 0)


def test_a_status_the_manual_does_not_list_is_invalid_not_a_condition(tpg):
    dev = _device(tpg)
    tpg.resp.readings[1] = (9, 1.0e-10)
    value, status = dev._read(_src(dev, "ch1"))
    assert math.isnan(value) and status == rd.STATUS_INVALID
    assert rd.status_text(status) == "" and dev._link is not None


def test_read_retries_a_transient_nak(tpg):
    dev = _device(tpg)
    tpg.resp.fail_next("PR1")
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    assert tpg.fake.sent.count("PR1") == 2
    assert dev._link is not None


def test_read_retries_a_silent_device(tpg):
    dev = _device(tpg)
    tpg.fake.drop_next_reply()                        # no ACK at all
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    assert tpg.fake.sent.count("PR1") == 2


def test_read_discards_a_stale_line_before_the_command(tpg):
    dev = _device(tpg)
    tpg.fake.inject("0,1.0000E-03")                   # left over from an old exchange
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    assert tpg.fake.sent.count("PR1") == 1            # flushed, not retried


def test_read_recovers_from_a_cut_ack_frame(tpg):
    dev = _device(tpg)
    tpg.fake.fragment_next(1)                         # ACK | late CR LF
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    assert tpg.fake.sent.count("PR1") == 2


def test_three_failures_drop_link_and_reopen_is_throttled(tpg):
    dev = _device(tpg)
    ch1 = _src(dev, "ch1")
    opens = len(tpg.port.opens)
    tpg.resp.fail_next("PR1", 3)
    value, status = dev._read(ch1)
    assert math.isnan(value) and status == rd.STATUS_FAILED == 1   # no reason: a failed read
    assert rd.status_text(status) == ""
    assert dev._link is None and not tpg.fake.is_open  # link dropped and closed
    assert "PR1 failed after 3" in dev._last_error

    tpg.port.fail = True                              # the port is gone for now
    value, status = dev._read(ch1)                    # first reopen try is immediate
    assert math.isnan(value) and status == 1
    assert len(tpg.port.opens) == opens + 1
    assert "could not open" in dev._last_error

    tpg.port.fail = False
    tpg.clock.advance(1.9)                            # inside the 2 s throttle
    value, status = dev._read(ch1)
    assert math.isnan(value) and status == 1
    assert len(tpg.port.opens) == opens + 1           # no open attempt

    tpg.clock.advance(0.2)                            # 2.1 s after the last try
    assert dev._read(ch1) == (8.4e-07, 0)
    assert len(tpg.port.opens) == opens + 2
    assert dev._link is not None
    assert dev._last_error is None                    # data flows: the link error is gone


def test_a_failed_reopen_error_clears_once_data_flows_but_not_a_foreign_one(tpg):
    """A reopen that met 'Access is denied' shows on the card until the link works
    again, then goes (B6: it used to stay until remove / re-add). An error someone
    else set meanwhile is not the link's to clear."""
    dev = _device(tpg)
    ch1 = _src(dev, "ch1")
    tpg.resp.fail_next("PR1", 3)
    dev._read(ch1)                                    # link dropped
    tpg.port.fail = access_denied(PORT)
    dev._read(ch1)                                    # the reopen is refused
    assert "Access is denied" in dev._last_error
    tpg.port.fail = False
    tpg.clock.advance(2.1)
    assert dev._read(ch1) == (8.4e-07, 0)
    assert dev._last_error is None
    tpg.resp.fail_next("PR1", 3)
    dev._read(ch1)
    dev._last_error = "write sen2 failed: NAK"        # set elsewhere, after the drop
    tpg.clock.advance(2.1)
    assert dev._read(ch1) == (8.4e-07, 0)
    assert dev._last_error == "write sen2 failed: NAK"


def test_connect_claims_before_opening_and_gives_up_on_a_held_port(tpg, monkeypatch):
    """A connect claims the port before it opens it; while a probe holds it the connect
    waits CONNECT_CLAIM_WAIT_S, then fails with PortBusy without having opened it."""
    monkeypatch.setattr(serial_arbiter, "CONNECT_CLAIM_WAIT_S", 0.05)
    dev = _device(tpg, connect=False)
    opens = len(tpg.port.opens)
    assert try_claim(PORT)                            # a discovery probe holds it
    try:
        with pytest.raises(PortBusy):
            dev.connect()
        assert len(tpg.port.opens) == opens and dev.status == Status.ERROR
    finally:
        serial_arbiter.release(PORT)
    dev.disconnect()                                  # a failed device's teardown…
    assert not is_claimed(PORT)
    assert try_claim(PORT)                            # …frees nothing it did not hold
    dev.disconnect()
    assert is_claimed(PORT)
    serial_arbiter.release(PORT)
    dev.connect()
    assert dev.status == Status.CONNECTED and is_claimed(PORT)
    dev.disconnect()
    assert not is_claimed(PORT)


# -- write path ------------------------------------------------------------------ #

def test_write_sensor_sends_sen_and_consumes_status(tpg):
    dev = _device(tpg)
    enq = tpg.fake.enquiries
    dev.write("sen2", True)
    assert tpg.fake.sent[-1] == "SEN,0,2,0,0,0,0"
    assert tpg.fake.enquiries == enq + 1              # the status line was fetched
    assert tpg.fake.pending is None and tpg.fake.in_waiting == 0
    assert tpg.resp.states == [0, 2, 0, 0, 2, 0]
    assert dev._sink_values["sen2"] is True

    dev.write("sen5", False)
    assert tpg.fake.sent[-1] == "SEN,0,0,0,0,1,0"
    assert tpg.resp.states == [0, 2, 0, 0, 1, 0]
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)   # line still in step


def test_write_raises_while_the_link_is_down(tpg):
    dev = _device(tpg)
    dev._drop_link("test")
    tpg.port.fail = True
    with pytest.raises(RuntimeError, match="link is down"):
        dev.write("sen2", True)
    assert dev._sink_values["sen2"] is False          # nothing was applied


def test_write_nak_raises_and_keeps_state(tpg):
    dev = _device(tpg)
    tpg.resp.fail_next("SEN,*")
    with pytest.raises(mod.ProtocolError, match="NAK"):
        dev.write("sen2", True)
    assert dev._sink_values["sen2"] is False
    assert tpg.resp.states[1] == 1


# -- gauges plugged in while it runs --------------------------------------------- #

def _look(env, dev):
    """The next poll cycle that asks what is plugged in."""
    env.clock.advance(mod.IDENT_INTERVAL_S)
    dev._before_cycle()


def _ids(dev):
    d = dev.describe()
    return [s.id for s in d.sources], [s.id for s in d.sinks]


def test_a_gauge_plugged_in_later_gets_its_channel(tpg):
    """Field report 2026-12-24: the device had to be removed and added again."""
    dev = _device(tpg)
    dev._before_cycle()
    assert not dev.take_sink_dirty()                  # nothing new: not announced again
    before = dev._sources, dev._sinks
    tpg.resp.idents[2], tpg.resp.states[2] = "PKR", 2
    dev._before_cycle()
    assert dev._sources is before[0]                  # not asked again yet
    _look(tpg, dev)
    assert _ids(dev) == (["ch1", "ch2", "ch3", "ch4", "ch5", "ch6"],
                         ["sen2", "sen3", "sen5"])
    ch3 = _src(dev, "ch3")
    assert (ch3.name, ch3.unit, ch3.prefer_log) == ("CH3 FullRange CC", "mbar", True)
    assert dev.describe().sources[2].uncertainty == mod.gauge_uncertainty("FullRange CC")
    assert dev._sink_values == {"sen2": False, "sen3": True, "sen5": True}
    assert dev.take_sink_dirty()                      # the app announces it again
    assert dev._read(ch3) == (8.4e-07, 0)
    dev.write("sen3", False)
    assert tpg.resp.states[2] == 1
    assert [len(x) for x in before] == [5, 2]         # replaced, never changed in place


def test_the_first_cycle_looks_so_an_old_probe_does_not_matter(tpg):
    """Discovery keeps its probe: a gauge plugged in between that and Add."""
    dev = _device(tpg, connect=False)
    tpg.resp.idents[2] = "TPR"
    dev.connect()
    dev._before_cycle()
    assert _ids(dev)[0] == ["ch1", "ch2", "ch3", "ch4", "ch5", "ch6"]


def test_a_controller_without_any_gauge_gets_its_first_one(tpg):
    tpg.resp.idents = ["noSen"] * 6
    dev = _device(tpg)
    dev._before_cycle()
    assert _ids(dev) == ([], []) and dev.describe().primary_source is None
    tpg.resp.idents[3] = "CMR"
    _look(tpg, dev)
    assert _ids(dev) == (["ch4"], [])
    assert dev.describe().primary_source == "ch4"


def test_an_unplugged_gauge_keeps_its_channel(tpg):
    dev = _device(tpg)
    dev.write("sen2", True)
    ids = _ids(dev)
    names = [s.name for s in dev._sources]
    for seen in ("noSen", "noIdent"):                 # unplugged; half plugged in
        tpg.resp.idents[1] = seen
        _look(tpg, dev)
        assert _ids(dev) == ids and [s.name for s in dev._sources] == names
        assert dev._sink_values["sen2"] is True and not dev.take_sink_dirty()
    tpg.resp.idents[1] = "IKR9"                       # and back
    _look(tpg, dev)
    assert _ids(dev) == ids and not dev.take_sink_dirty()


def test_another_type_on_a_channel_keeps_the_id(tpg):
    dev = _device(tpg)
    tpg.resp.idents[0], tpg.resp.states[0] = "PKR", 1     # was a Pirani
    tpg.resp.idents[1] = "CMR"                            # was a cold cathode: no toggle
    tpg.resp.idents[5] = "TPR"                            # was not recognised
    tpg.resp.states[4] = 1        # (CH5 switched on the front panel: not ours to follow)
    _look(tpg, dev)
    assert _ids(dev) == (["ch1", "ch2", "ch4", "ch5", "ch6"], ["sen1", "sen5"])
    assert [s.name for s in dev._sources] == [
        "CH1 FullRange CC", "CH2 Capacitance", "CH4 Capacitance", "CH5 FullRange CC",
        "CH6 Pirani"]
    assert dev._sink_values == {"sen1": False, "sen5": True}
    models = {s.id: s.uncertainty for s in dev.describe().sources}
    assert models["ch1"] == mod.gauge_uncertainty("FullRange CC") != mod.gauge_uncertainty(
        "Pirani")
    assert models["ch2"] == mod.gauge_uncertainty("Capacitance")


def test_a_reply_that_does_not_repeat_makes_no_channel(tpg):
    """The line has no checksum: a garbled TID is seen once, a gauge every time."""
    dev = _device(tpg)
    tpg.resp.idents[2] = "n#Sen"
    tpg.resp.after("TID", 1, lambda: tpg.resp.idents.__setitem__(2, "noSen"))
    _look(tpg, dev)
    assert _ids(dev)[0] == ["ch1", "ch2", "ch4", "ch5", "ch6"]
    tpg.resp.idents = ["TPR", "IKR9", "PKR"]          # cut short
    _look(tpg, dev)
    assert _ids(dev)[0] == ["ch1", "ch2", "ch4", "ch5", "ch6"] and dev._link is not None


# How an exchange fails: refused at once, no data after the ACK, a data line cut short.
HURT = {
    "refused": lambda t, cmd: t.resp.fail_next(cmd),
    "silent": lambda t, cmd: t.resp.after(cmd, 1, t.fake.drop_next_reply),
    "cut": lambda t, cmd: t.resp.after(cmd, 1, lambda: t.fake.fragment_next(1, skip=1)),
}


@pytest.mark.parametrize("cmd", ["TID", "UNI"])
@pytest.mark.parametrize("how", HURT)
def test_a_failed_look_costs_nothing(tpg, how, cmd):
    dev = _device(tpg)
    tpg.resp.idents[2] = "PKR"
    HURT[how](tpg, cmd)
    _look(tpg, dev)
    assert dev._link is not None and dev._last_error is None and not dev.take_sink_dirty()
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    _look(tpg, dev)
    assert "ch3" in _ids(dev)[0]


@pytest.mark.parametrize("how", HURT)
def test_a_new_gauge_never_shows_off_while_its_high_voltage_is_on(tpg, how):
    """Without a clear answer to "which are on" the gauge waits for the next look."""
    dev = _device(tpg)
    dev._before_cycle()
    tpg.resp.idents[2], tpg.resp.states[2] = "PKR", 2
    HURT[how](tpg, "SEN")
    _look(tpg, dev)
    assert "ch3" not in _ids(dev)[0] and dev._link is not None
    _look(tpg, dev)
    assert "ch3" in _ids(dev)[0] and dev._sink_values["sen3"] is True


def test_a_gauge_without_a_switch_needs_no_answer_about_switches(tpg):
    dev = _device(tpg)
    dev._before_cycle()
    tpg.resp.idents[2] = "TPR"
    tpg.resp.fail_next("SEN", 99)
    _look(tpg, dev)
    assert "ch3" in _ids(dev)[0]


def test_an_error_of_the_old_gauge_goes_with_it(tpg):
    dev = _device(tpg)
    dev.note_op_error("sink:sen2", "NAK")
    dev.note_op_error("sink:sen5", "NAK")
    tpg.resp.idents[1] = "CMR"                        # was a cold cathode: no toggle now
    _look(tpg, dev)
    assert dev.describe().last_error == "CH5 FullRange CC on write failed: NAK"


def test_a_late_poll_cycle_never_opens_the_port_again(tpg):
    """The poll thread outlives stop() while the controller does not answer; the port it
    opened then stayed open, unclaimed, with nobody left to close it."""
    dev = _device(tpg)
    dev.stop()
    dev.disconnect()
    opened = len(tpg.port.opens)
    tpg.clock.advance(60)
    dev._before_cycle()
    value, status = dev._read(_src(dev, "ch1"))
    assert dev._link is None and math.isnan(value) and status == rd.STATUS_FAILED
    assert len(tpg.port.opens) == opened
    dev.connect()                                     # added again: works as before
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)


def test_a_unit_changed_at_the_controller_is_converted(tpg):
    """The controller sends bare numbers: after a change to Pa on its front panel every
    value was 100 times too high under the old unit."""
    dev = _device(tpg)
    dev._before_cycle()
    tpg.resp.unit, tpg.resp.readings[1] = 2, (0, 8.4e-05)              # the same pressure
    _look(tpg, dev)
    value, status = dev._read(_src(dev, "ch1"))
    assert value == pytest.approx(8.4e-07) and status == rd.STATUS_OK
    assert _src(dev, "ch1").unit == "mbar" and not dev.take_sink_dirty()
    tpg.resp.idents[2], tpg.resp.readings[3] = "TPR", (0, 100.0)
    _look(tpg, dev)                                   # a new gauge: the device's unit too
    assert _src(dev, "ch3").unit == "mbar"
    assert dev._read(_src(dev, "ch3"))[0] == pytest.approx(1.0)
    tpg.resp.unit, tpg.resp.readings[1] = 1, (0, 7.5e-07)
    _look(tpg, dev)
    assert dev._read(_src(dev, "ch1"))[0] == pytest.approx(1e-06, rel=1e-3)       # Torr
    tpg.resp.unit = 0                                                             # and back
    _look(tpg, dev)
    assert dev._read(_src(dev, "ch1")) == (7.5e-07, 0)


def test_a_unit_reply_that_does_not_repeat_changes_nothing(tpg):
    dev = _device(tpg)
    dev._before_cycle()
    tpg.resp.unit = 2
    tpg.resp.after("UNI", 1, lambda: setattr(tpg.resp, "unit", 0))     # seen once
    _look(tpg, dev)
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0)
    tpg.resp.unit = 7                                                  # no such unit
    _look(tpg, dev)
    assert dev._read(_src(dev, "ch1")) == (8.4e-07, 0) and dev._link is not None


def test_a_unit_that_could_not_be_read_at_discovery_is_found_at_the_first_look(tpg):
    """The probe takes mbar when the controller does not say; the values were in Pa."""
    tpg.resp.unit = 2
    tpg.resp.readings[1] = (0, 8.4e-05)
    tpg.resp.fail_next("UNI")
    dev = _device(tpg)
    assert _src(dev, "ch1").unit == "mbar"
    dev._before_cycle()
    assert dev._read(_src(dev, "ch1"))[0] == pytest.approx(8.4e-07)


def test_a_controller_without_gauges_reopens_a_lost_port(tpg):
    """No channel to read, so nothing else notices the port has gone."""
    tpg.resp.idents = ["noSen"] * 6
    dev = _device(tpg)
    tpg.fake.is_open = False                          # USB pulled: the write raises
    dev._before_cycle()
    assert dev._link is None and "closed port" in dev._last_error
    tpg.resp.idents[0] = "TPR"
    _look(tpg, dev)
    assert _ids(dev)[0] == ["ch1"] and dev._last_error is None


def test_the_running_device_finds_the_gauge_by_itself(tpg, monkeypatch):
    """The real poll thread, from no gauge at all to a reading."""
    monkeypatch.setattr(mod, "IDENT_INTERVAL_S", 0.0)
    tpg.resp.idents = ["noSen"] * 6
    dev = _device(tpg)
    got, came = [], threading.Event()
    dev._rate_hz = 200.0
    dev.start(lambda r: (got.append(r), came.set()))
    assert not came.wait(0.05)
    tpg.resp.idents[4] = "PKR"
    assert came.wait(5.0)
    dev.stop()
    assert (got[0].source, got[0].value, got[0].status) == ("ch5", 8.4e-07, 0)


@pytest.mark.ui
def test_the_app_shows_the_new_channel(tpg, qapp, make_window):
    """Announced again, the channel is a source of its own, in no chart yet, also in a
    project with a curated list; one that somebody curated out stays out."""
    w = make_window()
    proj = w._project_mgr.active
    dev = _device(tpg)
    w.manager._active[dev.instance_id] = dev
    dev.set_uuid("u1")
    w.manager.active_changed.emit()
    w.dashboard.refresh_ports()
    proj.set_sources([{"key": "u1/ch1"}, {"key": "u1/ch4"}])     # ch2, 5, 6 curated out
    w._apply_source_lens()

    def plug(ch, ident):
        tpg.resp.idents[ch - 1] = ident
        _look(tpg, dev)
        w._refresh_dirty_sinks()                      # (the app's 2 s tick)
        qapp.processEvents()
    plug(3, "PKR")
    port = {p.key: p for p in w.dashboard.source_ports()}["u1/ch3"]
    assert port.online and port.name == "CH3 FullRange CC" and port.unit == "mbar"
    assert not w.dashboard._routes["u1/ch3"]
    assert proj.source_keys() == {"u1/ch1", "u1/ch4", "u1/ch3"} == w.dashboard.source_lens
    assert "new channel CH3 FullRange CC" in w.statusBar().currentMessage()
    rows = w.navigator._tree.findItems("ch3", Qt.MatchContains | Qt.MatchRecursive)
    assert [r.text(0) for r in rows] == ["CH3 FullRange CC · TPG 256 A"]  # not a bare id
    proj.set_sources([{"key": "u1/ch1"}])             # the user takes it out again
    plug(3, "TPR")                                    # another gauge there: no new channel
    w._looks = None                                   # (a restart: read from the settings)
    w.manager.active_changed.emit()
    qapp.processEvents()
    assert proj.source_keys() == {"u1/ch1"}
    w.manager._active.clear()


@pytest.fixture
def started(tpg, qapp, make_window):
    """``started(uid, *idents)``: the app starts with this controller in its session and
    these gauges plugged in; returns the active project's curated keys afterwards."""
    w = make_window()

    def run(uid, *idents, added=False, then=()):
        tpg.resp.idents[:] = [*idents, *["noSen"] * (6 - len(idents))]
        w._looks = None                               # read from the settings again
        dev = _device(tpg, connect=False)
        dev.set_uuid(uid)
        w.manager._active = {dev.instance_id: dev}
        w.manager.active_changed.emit()               # not connected yet: does not count
        if added:
            w.manager.device_added.emit(dev.instance_id)
            qapp.processEvents()                      # (its connect runs on its lane)
        dev.connect()
        if then:                                      # plugged in since it was found
            tpg.resp.idents[:len(then)] = then
            dev._before_cycle()
        w.manager.active_changed.emit()
        qapp.processEvents()
        dev.disconnect()
        return run.project.source_keys()
    run.window, run.project = w, w._project_mgr.active
    yield run
    w.manager._active = {}


@pytest.mark.ui
def test_which_projects_get_a_new_channel(started):
    proj, bar = started.project, started.window.statusBar()
    assert started("u2", "TPR") == set()              # met for the first time
    assert started("u2", "TPR", "TPR") == set()       # no curated list: all are shown
    assert "new channel CH2 Pirani" in bar.currentMessage()
    proj.set_sources([{"key": "other/ch1"}])
    assert started("u2", *["TPR"] * 3) == {"other/ch1"}          # not this project's device
    proj.set_sources([{"key": "u2/ch1"}])
    assert started("u2", *["TPR"] * 3) == {"u2/ch1"}             # nothing new since
    assert started("u2", *["TPR"] * 4) == {"u2/ch1", "u2/ch4"}   # plugged in meanwhile
    proj.set_sources([{"key": "u2/ch1"}])
    assert started("u2", "TPR") == {"u2/ch1"}
    assert started("u2", "TPR", "noSen", "TPR") == {"u2/ch1", "u2/ch3"}   # an input used
    assert started("u3") == {"u2/ch1", "u2/ch3"}                 # before, free since
    assert started("u3", "PKR") == {"u2/ch1", "u2/ch3", "u3/ch1"}         # its first gauge


@pytest.mark.ui
def test_a_gauge_plugged_in_between_discovery_and_add_is_shown(started):
    """The controller is offered as it was found, maybe long ago; its first look finds
    one more gauge before the app has seen it connected."""
    started.project.set_sources([{"key": "other/ch1"}])
    assert started("u5", "TPR", added=True, then=("TPR", "PKR")) == {
        "other/ch1", "u5/ch1", "u5/ch2"}


@pytest.mark.ui
def test_unreadable_looks_start_again(started):
    from ferrodac.ui._common import app_settings
    started.project.set_sources([{"key": "u6/ch1"}])
    for broken in ("[broken", '["u6"]', '{"u6": 3}'):
        app_settings().setValue("devices/channel_looks", broken)
        assert started("u6", "TPR", "TPR") == {"u6/ch1"}
    assert started("u6", "TPR", "TPR", "TPR") == {"u6/ch1", "u6/ch3"}


@pytest.mark.ui
def test_a_device_that_learns_its_channels_as_it_connects_adds_nothing(qapp, make_window):
    """Review of this change: a Shelly account has no channels until its server and key
    are restored, a Python device shows a placeholder while its instrument is off. Taken
    for new channels they put back what somebody had curated out, on every PC."""
    from ferrodac.core.base import BaseDevice
    from ferrodac.core.device import Interface, Source

    class Late(BaseDevice):
        driver = "latetest"

        def _read(self, src):
            return 1.0, 0
    w = make_window()
    proj = w._project_mgr.active
    proj.set_sources([{"key": "u7/a"}])
    dev = Late("late:1", "Late", Interface(kind="sim"))
    dev.set_uuid("u7")
    dev.connect()
    w.manager._active = {"late:1": dev}
    w.manager.active_changed.emit()
    for ids in (["value"], ["a", "b", "c"]):
        dev._sources = [Source(id=i, name=i) for i in ids]
        w.manager.active_changed.emit()
        qapp.processEvents()
    assert proj.source_keys() == {"u7/a"}
    w.manager._active = {}


@pytest.mark.ui
def test_an_open_configure_dialog_and_a_colleague_get_the_new_channel(tpg, make_window):
    from ferrodac.net import convert
    from ferrodac.ui.docks import ConfigDialog
    w, theirs = make_window(), make_window()
    dev = _device(tpg)
    dev.set_uuid("u4")
    w.manager._active[dev.instance_id] = dev
    dlg = ConfigDialog(w.manager, dev.instance_id)
    old = dlg._sink_widgets["sen5"]
    theirs.hub._on_catalog_gui("ADDED", convert.descriptor_to_proto(dev.describe()))
    w.manager.active_changed.emit()
    assert dlg._sink_widgets["sen5"] is old           # nothing changed: kept
    tpg.resp.idents[2], tpg.resp.states[2] = "PKR", 2
    _look(tpg, dev)
    w._refresh_dirty_sinks()
    assert {k: b.isChecked() for k, b in dlg._sink_widgets.items()} == {
        "sen2": False, "sen3": True, "sen5": True}
    assert [dlg._sinks_box.itemAt(i).widget().isHidden()
            for i in range(dlg._sinks_box.count())] == [False, False]
    theirs.hub._on_catalog_gui("UPDATED", convert.descriptor_to_proto(dev.describe()))
    ports = {p.key: p.name for p in theirs.dashboard.source_ports()}
    assert ports["u4/ch3"] == "CH3 FullRange CC"
    assert "u4#sen3" in theirs.dashboard._sinks
    dlg.close()
    dlg.deleteLater()
    w.manager._active.clear()


# -- discovery ------------------------------------------------------------------- #

def test_discover_probes_each_port_once_and_skips_held_ones(tpg, monkeypatch):
    ports = [SimpleNamespace(device=PORT, serial_number="TPG123", location="1-1.2:1.0"),
             SimpleNamespace(device="COM_HELD", serial_number="", location=None)]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    assert mod.list_ports() == [PORT, "COM_HELD"]
    with SERIAL_LOCK:
        PORTS_IN_USE.add("COM_HELD")                  # held open by another driver
    try:
        found = TPG256ADevice.discover()
        assert [d.instance_id for d in found] == [f"tpg:{PORT}"]
        assert found[0].describe().hardware_id == "TPG256A:TPG123"
        assert tpg.port.opens == [(PORT, 9600)]       # COM_HELD never touched
        assert others_kept_away(PORT)

        assert len(TPG256ADevice.discover()) == 1     # cached verdict, no re-probe
        assert tpg.port.opens == [(PORT, 9600)]

        ports[:] = ports[1:]                          # the gauge is unplugged
        assert TPG256ADevice.discover() == []
        assert PORT not in TPG256ADevice._cache
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard("COM_HELD")


def test_discover_holds_a_port_only_while_probing_and_skips_one_claimed_mid_sweep(
        tpg, monkeypatch):
    """Each port is claimed for the length of its probe only; a port a device claims
    while the sweep is on another one is left alone (B1) and probed on the next pass
    once it is free again."""
    ports = [SimpleNamespace(device=PORT, serial_number="", location=None),
             SimpleNamespace(device="COM_LATE", serial_number="", location=None)]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    real_probe = mod.probe_port
    seen: list = []
    late: list = []

    def probe(p):
        seen.append((p, is_claimed(p)))
        if not late:                                  # a device starts connecting
            late.append(({PORT, "COM_LATE"} - {p}).pop())
            assert try_claim(late[0])
        return real_probe(p)
    monkeypatch.setattr(mod, "probe_port", probe)
    try:
        assert len(TPG256ADevice.discover()) == 1
        assert seen == [(seen[0][0], True)]           # claimed while probing, once
        assert not is_claimed(seen[0][0])             # released after
        assert late[0] not in TPG256ADevice._cache    # never probed, no verdict
    finally:
        serial_arbiter.release(late[0])
    assert len(TPG256ADevice.discover()) == 2         # free again: probed now
    assert [p for p, _ in seen] == [seen[0][0], late[0]]


def test_a_busy_port_is_not_cached_and_is_found_on_the_next_pass(tpg, monkeypatch):
    """An open refused with 'Access is denied' is no verdict (B4: it used to cache the
    port as 'not a TPG' until a restart): the port is probed again next pass."""
    ports = [SimpleNamespace(device=PORT, serial_number="", location=None)]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(ports))
    tpg.port.fail = access_denied(PORT)
    with pytest.raises(Exception, match="Access is denied"):
        mod.probe_port(PORT)                          # a busy open raises, never None
    assert TPG256ADevice.discover() == []
    assert PORT not in TPG256ADevice._cache and not is_claimed(PORT)
    tpg.port.fail = False
    assert [d.instance_id for d in TPG256ADevice.discover()] == [f"tpg:{PORT}"]
