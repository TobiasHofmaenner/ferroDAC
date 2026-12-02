"""Ferrovac LSA3.1 ion-pump controller driver: the dependency-free LSA31
controller plus the BaseDevice wrapper, exercised against a fake serial port
that emulates the instrument's line protocol (115200/LF) — no hardware.
Protocol reference: SWFWLSA3.1 docs/programming-manual.md rev A."""
import math

import pytest

pytest.importorskip("serial")

import ferrodac.devices.lsa31 as mod  # noqa: E402
from ferrodac.devices.lsa31 import (  # noqa: E402
    LSA31,
    LSA31Device,
    LSA31Error,
    ST_BATT_CRIT,
    ST_HV_ON,
    ST_NO_TSENS,
    ST_OVERLOAD,
    _parse_idn,
    probe_port,
)

IDN = "Ferrovac,LSA3.1,LSA31-000042,0.7.0"


class FakeSerial:
    """Minimal LSA3.1 emulator: answers the commands the driver uses, one line
    in → one line out (manual §4.1), LF-terminated."""

    def __init__(self, *a, idn=IDN, **k):
        self.state = {
            "outp": 0, "sens": float("nan"), "filt": 4,
            "curr": 8.9e-8, "hv": 5.002e3, "temp": 22.8, "vbat": 7.91,
            "status": 0x00, "refuse_outp": False,
        }
        self._idn = idn
        self._out = b""
        self.meas_count = 0                    # MEAS? transactions (cache test)
        self.is_open = True
        self.idn_fail = 0                      # first N *IDN? return ERR (first-connect #9)
        self.commands = []                     # every line the host sent (for asserts)

    # -- pyserial surface the controller touches --
    def reset_input_buffer(self):
        self._out = b""

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def write(self, data: bytes):
        line = data.decode().strip()
        self._out += (self._respond(line) + "\n").encode()
        return len(data)

    def read_until(self, term):
        out, self._out = self._out, b""
        return out

    # -- the instrument --
    def _num(self, v):
        return f"{v:.5e}" if not math.isnan(v) else "nan"

    def _respond(self, line: str) -> str:
        self.commands.append(line)
        cmd = line.upper()
        s = self.state
        if cmd == "*IDN?":
            if self.idn_fail > 0:                  # first-connect transient / leftover (#9)
                self.idn_fail -= 1
                return 'ERR,1,"Unknown command"'
            return self._idn
        if cmd == "*CLS":
            return "OK"
        if cmd == "MEAS?":
            self.meas_count += 1
            status = s["status"] | (ST_HV_ON if s["outp"] else 0)
            pres = s["curr"] * s["sens"] if not math.isnan(s["sens"]) else float("nan")
            return (f"{self._num(s['curr'])},{self._num(pres)},"
                    f"{self._num(s['hv'])},{self._num(s['temp'])},"
                    f"{self._num(s['vbat'])},0x{status:02x}")
        if cmd in ("OUTP ON", "OUTP OFF"):
            if s["refuse_outp"]:
                return 'ERR,4,"Command refused"'
            s["outp"] = 1 if cmd.endswith("ON") else 0
            return "OK"
        if cmd == "OUTP?":
            return str(s["outp"])
        if cmd.startswith("CONF:PUMP:SENS "):
            s["sens"] = float(line.split(" ", 1)[1])
            return "OK"
        if cmd == "CONF:PUMP:SENS?":
            return self._num(s["sens"])
        if cmd.startswith("CONF:FILT "):
            n = int(line.split(" ", 1)[1])
            if not 1 <= n <= 16:
                return 'ERR,3,"Parameter out of range"'
            s["filt"] = n
            return "OK"
        if cmd == "CONF:FILT?":
            return str(s["filt"])
        if cmd == "SYST:ERR?":
            return '0,"No error"'
        return 'ERR,1,"Unknown command"'


@pytest.fixture
def fake(monkeypatch):
    """Route LSA31.open at a FakeSerial; yields the shared instance. The devices _device()
    connected are disconnected at teardown, so the shared port registry is left clean
    for the next test (and test file)."""
    fs = FakeSerial()
    fs.devices = []
    monkeypatch.setattr(mod.serial, "Serial", lambda *a, **k: fs)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    import ferrodac.core.serial_connect as sc           # the handshake helper's own settle sleep
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    yield fs
    for dev in fs.devices:
        dev._disconnect()


# -- controller ------------------------------------------------------------- #

def test_idn_and_meas_parse(fake):
    with LSA31("/dev/ttyACM0") as lsa:
        assert lsa.idn() == IDN
        m = lsa.meas()
        assert m.current == pytest.approx(8.9e-8)
        assert math.isnan(m.pressure)          # no sensitivity configured
        assert m.voltage == pytest.approx(5002.0)
        assert m.status == 0x00


def test_refused_output_raises_never_silent(fake):
    """ERR,4 (battery critical etc.) must raise — the UI may never believe an
    enable the instrument declined (the QMS-filament audit lesson)."""
    fake.state["refuse_outp"] = True
    with LSA31("/dev/ttyACM0") as lsa:
        with pytest.raises(LSA31Error, match="error 4"):
            lsa.output(True)
        assert fake.state["outp"] == 0


def test_1200_baud_is_rejected_as_bootloader_trigger(fake):
    with pytest.raises(LSA31Error, match="bootloader"):
        LSA31("/dev/ttyACM0", baud=1200)


def test_sensitivity_makes_pressure_live(fake):
    with LSA31("/dev/ttyACM0") as lsa:
        lsa.set_sensitivity(2.7e4)
        m = lsa.meas()
        assert m.pressure == pytest.approx(8.9e-8 * 2.7e4)


# -- identity / discovery ----------------------------------------------------- #

def test_parse_idn_accepts_lsa31_only():
    assert _parse_idn(IDN) == ("LSA31-000042", "0.7.0")
    assert _parse_idn("KEITHLEY INSTRUMENTS INC.,MODEL 6221,x,y") is None
    assert _parse_idn("Ferrovac,TPG300,x,y") is None
    assert _parse_idn("garbage") is None


def test_probe_port_identifies_and_closes(fake):
    res = probe_port("/dev/ttyACM0")
    assert res is not None and res.serial == "LSA31-000042"
    assert res.firmware == "0.7.0"
    assert not fake.is_open                    # probe never holds the port


def test_first_connect_retries_past_a_transient_idn_err(fake):
    """A first *IDN? that returns ERR (a first-write transient / a device-side leftover) no
    longer fails the connect — the shared handshake retries past it (issue #9)."""
    fake.idn_fail = 1
    assert probe_port("/dev/ttyACM0") is not None         # discovery recovers past the ERR
    fake.idn_fail = 1
    dev = _device(fake)                                   # …and so does _connect
    assert dev._lsa is not None


def test_warmup_writes_lone_terminator_before_first_idn(fake):
    probe_port("/dev/ttyACM0")
    assert "" in fake.commands
    assert fake.commands.index("") < fake.commands.index("*IDN?")


def test_open_is_exclusive_on_posix_only(monkeypatch):
    """LSA3.1 open() now takes POSIX exclusive access (it was MISSING — the real #6 gap)."""
    captured = {}
    monkeypatch.setattr(mod.serial, "Serial",
                        lambda port, baud, **kw: (captured.update(kw), FakeSerial())[1])
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    import ferrodac.core.serial_connect as sc
    monkeypatch.setattr(sc.sys, "platform", "linux")
    LSA31("/dev/ttyACM0").open()
    assert captured.get("exclusive") is True
    captured.clear()
    monkeypatch.setattr(sc.sys, "platform", "win32")
    LSA31("/dev/ttyACM0").open()
    assert "exclusive" not in captured


def test_first_connect_all_retries_fail_behaves_as_today(fake):
    """Every *IDN? failing → discovery None, _connect raises, port left clean (never-worse)."""
    from ferrodac.core.serial_arbiter import PORTS_IN_USE
    PORTS_IN_USE.discard("/dev/ttyACM0")                  # clean any leak from a prior test
    fake.idn_fail = 99
    assert probe_port("/dev/ttyACM0") is None
    fake.idn_fail = 99
    dev = LSA31Device(mod.ProbeResult(port="/dev/ttyACM0", serial="X", firmware="Y"))
    with pytest.raises(RuntimeError, match="not an LSA3.1"):
        dev._connect()
    assert "/dev/ttyACM0" not in PORTS_IN_USE            # the FAILED connect didn't add it


# -- BaseDevice wrapper -------------------------------------------------------- #

def _device(fake) -> LSA31Device:
    dev = LSA31Device(mod.ProbeResult(port="/dev/ttyACM0",
                                      serial="LSA31-000042", firmware="0.7.0"))
    dev._connect()
    fake.devices.append(dev)
    return dev


def _read(dev, sid):
    src = next(s for s in dev._sources if s.id == sid)
    return dev._read(src)


def test_device_reads_all_channels_from_one_transaction(fake):
    dev = _device(fake)
    fake.meas_count = 0
    values = {sid: _read(dev, sid) for sid in
              ("current", "pressure", "hv", "temp", "vbat")}
    assert fake.meas_count == 1                # ONE MEAS? served the whole cycle
    assert values["current"] == (pytest.approx(8.9e-8), 0)
    assert values["hv"] == (pytest.approx(5002.0), 0)
    assert values["vbat"] == (pytest.approx(7.91), 0)
    v, st = values["pressure"]
    assert math.isnan(v) and st == 0           # honest nan until sensitivity set


def test_hv_readback_reflects_external_toggle_and_marks_dirty(fake):
    """The poll reads HV state back from the status byte, so HV toggled on the front
    panel (not by us) updates the sink value and flags a re-announce — the config UIs
    then reflect real state (§5.3/§7.5)."""
    fake.state["outp"] = 1
    dev = _device(fake)
    assert dev._sink_values["hv_enable"] is True     # seeded from get_output() on connect
    dev.take_sink_dirty()                             # clear connect-time dirt

    fake.state["outp"] = 0                             # someone toggles HV off externally
    dev._meas = None                                  # force a fresh MEAS on the next poll
    _read(dev, "hv")
    assert dev._sink_values["hv_enable"] is False     # readback caught the change
    assert dev.take_sink_dirty() is True              # …and flagged a re-announce

    dev._meas = None                                  # a poll with NO change → no re-flag
    _read(dev, "hv")
    assert dev.take_sink_dirty() is False


def test_overload_invalidates_current_and_pressure_only(fake):
    dev = _device(fake)
    fake.state["status"] = ST_OVERLOAD
    fake.state["sens"] = 2.7e4
    dev._meas = None                           # force a re-query
    v, st = _read(dev, "current")
    assert math.isnan(v) and st == 1
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == 1
    v, st = _read(dev, "hv")                   # HV/vbat stay valid
    assert v == pytest.approx(5002.0) and st == 0


def test_no_temp_sensor_flags_temp_bad(fake):
    dev = _device(fake)
    fake.state["status"] = ST_NO_TSENS
    fake.state["temp"] = float("nan")
    dev._meas = None
    v, st = _read(dev, "temp")
    assert math.isnan(v) and st == 1


def test_battery_critical_is_a_warning_not_bad_data(fake):
    dev = _device(fake)
    fake.state["status"] = ST_BATT_CRIT
    dev._meas = None
    v, st = _read(dev, "vbat")
    assert v == pytest.approx(7.91) and st == 0


def test_hv_sink_roundtrip_and_seeding(fake):
    fake.state["outp"] = 1                     # instrument already running
    dev = _device(fake)
    assert dev._sink_values["hv_enable"] is True   # seeded from the REAL state
    sink = next(s for s in dev._sinks if s.id == "hv_enable")
    dev._write(sink, False)
    assert fake.state["outp"] == 0


def test_refused_hv_write_raises_through_the_device(fake):
    dev = _device(fake)
    fake.state["refuse_outp"] = True
    sink = next(s for s in dev._sinks if s.id == "hv_enable")
    with pytest.raises(LSA31Error, match="error 4"):
        dev._write(sink, True)


def test_options_apply_to_the_instrument(fake):
    dev = _device(fake)
    dev._on_option("pump_sens", "2.7e4")
    assert fake.state["sens"] == pytest.approx(2.7e4)
    dev._on_option("filter", "8")
    assert fake.state["filt"] == 8
    with pytest.raises(LSA31Error):            # ERR,3 surfaces, never swallowed
        dev._on_option("filter", "99")


# -- serial port claims (core.serial_arbiter) -------------------------------------- #

def _ports(monkeypatch, *names):
    rows = [type("P", (), {"device": n})() for n in names]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(rows))


def test_discover_holds_a_port_only_while_probing_and_skips_one_claimed_mid_sweep(
        fake, monkeypatch):
    """Each port is claimed for the length of its probe only; a port a device claims
    while the sweep is on another one is left alone (B1) and probed on the next pass
    once it is free again."""
    from ferrodac.core.serial_arbiter import is_claimed, release, try_claim
    monkeypatch.setattr(LSA31Device, "_cache", {})
    _ports(monkeypatch, "/dev/ttyACM1", "/dev/ttyACM2")
    real_probe = mod.probe_port
    seen: list = []
    late: list = []

    def probe(p):
        seen.append((p, is_claimed(p)))
        if not late:                                  # a device starts connecting
            late.append(({"/dev/ttyACM1", "/dev/ttyACM2"} - {p}).pop())
            assert try_claim(late[0])
        return real_probe(p)
    monkeypatch.setattr(mod, "probe_port", probe)
    try:
        assert len(LSA31Device.discover()) == 1
        assert seen == [(seen[0][0], True)] and not is_claimed(seen[0][0])
        assert late[0] not in LSA31Device._cache      # never probed, no verdict
    finally:
        release(late[0])
    LSA31Device.discover()
    assert [p for p, _ in seen] == [seen[0][0], late[0]]


def test_a_busy_port_is_not_cached_and_is_found_on_the_next_pass(fake, monkeypatch):
    """An open refused with 'Access is denied' is no verdict (B4: it used to cache the
    port as 'not an LSA3.1' until a restart): the port is probed again next pass."""
    from winserial_fake import access_denied

    from ferrodac.core.serial_arbiter import is_claimed
    monkeypatch.setattr(LSA31Device, "_cache", {})
    _ports(monkeypatch, "/dev/ttyACM0")

    def refuse(port, *a, **k):
        raise access_denied(port)
    monkeypatch.setattr(mod.serial, "Serial", refuse)
    with pytest.raises(Exception, match="Access is denied"):
        probe_port("/dev/ttyACM0")                    # a busy open raises, never None
    assert LSA31Device.discover() == []
    assert LSA31Device._cache == {} and not is_claimed("/dev/ttyACM0")
    monkeypatch.setattr(mod.serial, "Serial", lambda *a, **k: fake)
    assert [d.instance_id for d in LSA31Device.discover()] == ["lsa31:LSA31-000042"]
