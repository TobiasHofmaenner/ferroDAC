"""Pfeiffer TPG 256 A (MaxiGauge) driver against the Pfeiffer fake.

Identification (TID tokens -> gauges), probing (unit / firmware / states, retries,
baud fallback), the read path (status mapping, retry, link drop and the throttled
reopen), the SEN write, and discovery. The instrument is ``TPGResponder`` behind
``FakePfeifferSerial`` (tests/pfeiffer_fake.py); the driver's clock is a
``faults.FakeClock`` and its sleeps advance it instantly.
"""

import math
from types import SimpleNamespace

import pytest

from faults import fake_clock
from pfeiffer_fake import FakePfeifferSerial, FakePort, TPGResponder

import ferrodac.devices.tpg256a as mod
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK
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


@pytest.mark.parametrize("status", [1, 2, 3, 4, 5, 6])
def test_read_maps_nonzero_status_to_nan_with_status(tpg, status):
    dev = _device(tpg)
    tpg.resp.readings[1] = (status, 1.0e-10)
    value, got = dev._read(_src(dev, "ch1"))
    assert math.isnan(value) and got == status
    assert dev._link is not None                      # a status is not a link fault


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
    assert math.isnan(value) and status == 1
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

        assert len(TPG256ADevice.discover()) == 1     # cached verdict, no re-probe
        assert tpg.port.opens == [(PORT, 9600)]

        ports[:] = ports[1:]                          # the gauge is unplugged
        assert TPG256ADevice.discover() == []
        assert PORT not in TPG256ADevice._cache
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard("COM_HELD")
