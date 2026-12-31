"""Ferrovac LSA3.1 ion-pump controller driver: the dependency-free LSA31
controller plus the BaseDevice wrapper, exercised against a fake serial port
that emulates the instrument's line protocol (115200/LF) — no hardware.
Protocol reference: SWFWLSA3.1 docs/programming-manual.md rev A; the fake follows
firmware v0.12.0 (lib/core/protocol.cpp, src/main.cpp)."""
import inspect
import math
import re
import struct

import pytest

pytest.importorskip("serial")

from port_looks import others_kept_away  # noqa: E402

import ferrodac.devices.lsa31 as mod  # noqa: E402
from ferrodac.core.reading import STATUS_SENSOR_OFF, STATUS_UNDERRANGE, status_text  # noqa: E402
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

# The current-calibration part of the record (CAL? order, up to hv_gain): a commissioned
# unit's, and what calDefaults loads for a blank/corrupt record or CAL:DEF.
COMMISSIONED = dict(offset=8123, sens=1.23456e-10, n=11, rmse=2.1e-12, r2=0.999998,
                    sens_se=3.4e-15, offset_se=0.8, lo=-1e-6, hi=1e-4, hv_gain=17.6,
                    date="2026-06-30", ref="K6221:SN4512345", pump_ref="")
DEFAULTS = dict(offset=0, sens=1.0, n=0, rmse=0.0, r2=0.0, sens_se=0.0, offset_se=0.0,
                lo=0.0, hi=0.0, hv_gain=17.6, date="", ref="", pump_ref="")
_STATS = ("rmse", "r2", "sens_se", "offset_se", "lo", "hi", "hv_gain")
# strtod's accepted prefix (protocol.cpp parses numbers with strtod / strtol)
_STRTOD = re.compile(r"\s*[+-]?(?:nan|inf(?:inity)?|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)",
                     re.IGNORECASE)


def _f32(v: float) -> float:
    """``v`` as the firmware's ``float`` holds it."""
    try:
        return struct.unpack("<f", struct.pack("<f", v))[0]
    except OverflowError:
        return math.copysign(math.inf, v)


class FakeSerial:
    """Minimal LSA3.1 emulator after firmware v0.12.0: answers the commands the driver
    uses, one line in → one line out (manual §4.1), LF-terminated. Lines are assembled
    in the rear UART's 24-byte buffer as src/main.cpp does: past 23 characters the
    buffer is dropped and reading goes on, so an over-long line's TAIL runs as a
    command of its own. Settings live in RAM (``state``, ``cal``) until CAL:STOR
    copies the whole record into ``eeprom``."""

    LINE_CAP = 24                              # g_uartBuf (one byte is the NUL)

    def __init__(self, *a, idn=IDN, **k):
        self.state = {
            "outp": 0, "sens": 0.0, "filt": 4,  # pump_sens 0 = no pump paired (calDefaults)
            "curr": 8.9e-8, "hv": 5.002e3, "temp": 22.8, "vbat": 7.91,
            "status": 0x00, "refuse_outp": False,
        }
        self.cal = dict(COMMISSIONED)          # RAM calibration record (a commissioned unit)
        self.eeprom = None                     # the record as of the last CAL:STOR
        self.tst = 0                           # *TST? answer
        self.after_store = None                # hook run by CAL:STOR
        self.after_set = None                  # hook run by a CONF:* set (read-back tests)
        self.garble = None                     # line -> the line the firmware receives
        self._idn = idn
        self._out = b""
        self._line = ""                        # the firmware's line-assembly buffer
        self.meas_count = 0                    # MEAS? transactions (cache test)
        self.is_open = True
        self.idn_fail = 0                      # first N *IDN? return ERR (first-connect #9)
        self.commands = []                     # every line the host sent (for asserts)
        self.parsed = []                       # every line the firmware parsed

    # -- pyserial surface the controller touches --
    def reset_input_buffer(self):
        self._out = b""

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def write(self, data: bytes):
        text = data.decode()
        self.commands.append(text.strip())
        for ch in text:                        # main.cpp pump(): one char at a time
            if ch in "\r\n":
                if self._line:
                    line, self._line = self._line, ""
                    self._out += (self._respond(line) + "\n").encode()
            elif len(self._line) < self.LINE_CAP - 1:
                self._line += ch
            else:
                self._line = ""                # overflow: drop, keep reading
        return len(data)

    def read_until(self, term):
        out, self._out = self._out, b""
        return out

    # -- the instrument --
    def _num(self, v):
        return f"{_f32(v):.5e}" if not math.isnan(v) else "nan"   # fmtNum

    def _cal_line(self) -> str:
        c, s = self.cal, self.state
        fields = [f"ch=curr;offset={c['offset']}", f"sens={self._num(c['sens'])}",
                  f"n={c['n']}", *(f"{k}={self._num(c[k])}" for k in _STATS),
                  f"pump_sens={self._num(s['sens'])}", f"date={c['date']}",
                  f"ref={c['ref']}", f"pump_ref={c['pump_ref']}", f"filt={s['filt']}",
                  "ver=2"]
        return ";".join(fields)[:255]

    def _respond(self, line: str) -> str:
        line = line.strip()
        if self.garble:
            line = self.garble(line)
        self.parsed.append(line)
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
            pres = s["curr"] * s["sens"] if s["sens"] > 0 else float("nan")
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
            m = _STRTOD.match(line[len("CONF:PUMP:SENS "):])
            if not m:                              # only a non-number is refused
                return 'ERR,3,"parameter out of range"'
            s["sens"] = _f32(float(m.group(0)))
            if self.after_set:
                self.after_set()
            return "OK"
        if cmd == "CONF:PUMP:SENS?":
            return self._num(s["sens"])
        if cmd.startswith("CONF:FILT "):
            n = int(line.split(" ", 1)[1])
            if not 1 <= n <= 16:
                return 'ERR,3,"Parameter out of range"'
            s["filt"] = n
            if self.after_set:
                self.after_set()
            return "OK"
        if cmd == "CONF:FILT?":
            return str(s["filt"])
        if cmd == "SYST:ERR?":
            return '0,"No error"'
        if cmd == "CAL?":
            return self._cal_line()
        if cmd == "CAL:STOR":                      # Board::commit: the whole RAM record
            self.eeprom = {**self.cal, "pump_sens": s["sens"], "filt": s["filt"]}
            if self.after_store:
                self.after_store()
            return "OK"
        if cmd == "*TST?":
            return str(self.tst)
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


# -- command line length (firmware v0.12.0: 24-byte rear-UART line buffer) ------------- #

def test_the_fake_runs_an_over_long_lines_tail_like_the_firmware(fake):
    """The field failure (fw 0.12.0, rear UART): the 27-character line the driver used
    to send lost its head in the line buffer and its tail ran as a command."""
    fake.write(b"CONF:PUMP:SENS 1.763000e-02\n")
    assert fake.parsed == ["-02"]
    assert fake.read_until(b"\n") == b'ERR,1,"Unknown command"\n'
    assert fake.state["sens"] == 0.0


def test_an_over_long_line_is_refused_before_it_is_written(fake):
    with LSA31("/dev/ttyACM0") as lsa:
        with pytest.raises(LSA31Error, match="at most 23"):
            lsa.command("CONF:PUMP:SENS 1.763000e-02")
    assert fake.commands == []


def test_every_command_the_driver_sends_fits_the_line_buffer(fake):
    """Every controller method that talks to the instrument, the sensitivity over a
    wide range of magnitudes, against the 23-character limit; and every line reached
    the firmware whole (none was cut by its buffer)."""
    calls = {
        "idn": (), "clear_status": (), "error": (), "meas": (), "output": (False,),
        "get_output": (), "self_test": (), "set_sensitivity": (0.01763,),
        "get_sensitivity": (), "set_filter": (16,), "get_filter": (), "cal_record": (),
        "store": (), "apply_sensitivity": (1.234e-6,), "apply_filter": (2,),
        "persist_sensitivity": (1.2e-5,), "persist_filter": (1,),
    }
    transport = {"open", "close", "query", "command"}   # framing only: no line of their own
    methods = {n for n, _ in inspect.getmembers(LSA31, inspect.isfunction)
               if not n.startswith("_")} - transport
    assert methods == set(calls)                        # a new method needs a row here
    with LSA31("/dev/ttyACM0") as lsa:
        for name, args in calls.items():
            getattr(lsa, name)(*args)
        for exp in range(-12, 13):
            for mant in (1.0, 1.234, 1.763, 9.9994):
                v = mant * 10.0 ** exp
                if not mod.SENS_MIN <= v <= mod.SENS_MAX:
                    with pytest.raises(LSA31Error, match="out of range"):
                        lsa.set_sensitivity(v)
                    continue
                lsa.set_sensitivity(v)                  # every value in range fits
                assert fake.state["sens"] == pytest.approx(v, rel=5e-4)
    assert max(len(c) for c in fake.commands) <= mod.MAX_LINE == FakeSerial.LINE_CAP - 1
    assert fake.parsed == fake.commands                 # nothing was split by the buffer


@pytest.mark.parametrize("value, text", [
    (0.01763, "0.01763"), (1.763e-2, "0.01763"), (0.0176349, "0.01763"),
    (1.2e-5, "1.2e-5"), (1.763e-4, "1.763e-4"), (2.7e4, "27000"), (1e6, "1e6"),
    (1e-6, "1e-6"), (1.234e-6, "1.234e-6"), (999949, "999900"), (5, "5"),
])
def test_sensitivity_is_sent_compactly(value, text):
    assert mod._sens_arg(value) == text
    assert len("CONF:PUMP:SENS " + text) <= mod.MAX_LINE


@pytest.mark.parametrize("value, match", [
    (0.0, "finite number > 0"), (-0.01763, "finite number > 0"),
    (float("nan"), "finite number > 0"), (float("inf"), "finite number > 0"),
    (1.234e-10, "out of range"), (1.234e100, "out of range"),
    # short forms the firmware's 32-bit float turns into inf / 0
    (1e39, "out of range"), (1.763e42, "out of range"), (1.76e-42, "out of range"),
    (1e-50, "out of range"), (9.9994e-7, "out of range"), (1.0001e6, "out of range"),
])
def test_an_invalid_sensitivity_never_reaches_the_instrument(fake, value, match):
    """The firmware takes any number for CONF:PUMP:SENS (no range check in v0.12.0)
    and holds it as a 32-bit float, so the host refuses one that is not finite and
    > 0 or lies outside SENS_MIN..SENS_MAX."""
    with LSA31("/dev/ttyACM0") as lsa:
        with pytest.raises(LSA31Error, match=match):
            lsa.persist_sensitivity(value)
    assert fake.commands == [] and fake.state["sens"] == 0.0 and fake.eeprom is None


def test_a_sensitivity_whose_form_does_not_fit_the_line_is_refused(fake, monkeypatch):
    """The line-length guard behind the range check: with more digits than the value
    field holds, a value is refused before anything is sent."""
    monkeypatch.setattr(mod, "SENS_DIGITS", 8)
    with LSA31("/dev/ttyACM0") as lsa:
        with pytest.raises(LSA31Error, match="cannot be sent"):
            lsa.set_sensitivity(1.2345678e-5)
    assert fake.commands == []


# -- CAL? record / CAL:STOR guard ----------------------------------------------------- #

def test_parse_cal_record_reads_the_firmware_format():
    parse_cal_record, cal_record_is_default = mod.parse_cal_record, mod.cal_record_is_default
    v012 = ("ch=curr;offset=8123;sens=1.23456e-10;n=11;rmse=2.10000e-12;r2=9.99998e-01;"
            "sens_se=3.40000e-15;offset_se=8.00000e-01;lo=-1.00000e-06;hi=1.00000e-04;"
            "hv_gain=1.76000e+01;pump_sens=1.76300e-02;date=2026-06-30;"
            "ref=K6221;date=x;pump_ref=;filt=8;ver=2")
    rec = parse_cal_record(v012)
    assert rec["offset"] == "8123" and rec["sens"] == "1.23456e-10"
    assert rec["pump_sens"] == "1.76300e-02" and rec["filt"] == "8"
    assert rec["date"] == "2026-06-30"                  # the free-text ref can't override it
    assert rec["ref"] == "K6221" and rec["pump_ref"] == ""
    assert not cal_record_is_default(rec)
    defaults_v012 = ("ch=curr;offset=0;sens=1.00000e+00;n=0;rmse=0.00000e+00;"
                     "r2=0.00000e+00;sens_se=0.00000e+00;offset_se=0.00000e+00;"
                     "lo=0.00000e+00;hi=0.00000e+00;hv_gain=1.76000e+01;"
                     "pump_sens=0.00000e+00;date=;ref=;pump_ref=;filt=8;ver=2")
    assert cal_record_is_default(parse_cal_record(defaults_v012))
    defaults_v04 = ("ch=curr;offset=0;sens=1;n=0;rmse=0;r2=0;sens_se=0;offset_se=0;lo=0;"
                    "hi=0;hv_gain=17.6;pump_sens=0;date=;ref=;pump_ref=;ver=1")   # %g era
    assert cal_record_is_default(parse_cal_record(defaults_v04))
    undated = v012.replace("date=2026-06-30;", "date=;")
    assert cal_record_is_default(parse_cal_record(undated))
    with pytest.raises(LSA31Error, match="unparseable CAL"):
        cal_record_is_default(parse_cal_record("garbage"))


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
    fake.state["outp"] = 1                     # HV on: the pump measures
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


# -- pressure validity (user, 2026-12-18): HV off and <= 0 are no pressure -------------- #

def test_with_the_hv_off_the_pump_reports_no_pressure(fake):
    """The pressure is the pump current times its sensitivity: with the HV output
    off that current is the electrometer's offset and noise, not a pressure. The
    pressure is "Sensor off" (no value: a gap, nothing stored); the current itself
    is still a measurement."""
    fake.state.update(outp=0, sens=2.7e4, curr=3.1e-9)
    dev = _device(fake)
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == STATUS_SENSOR_OFF
    assert status_text(st) == "Sensor off"
    assert _read(dev, "current") == (pytest.approx(3.1e-9), 0)


@pytest.mark.parametrize("curr", [-4.2e-11, -0.0, 0.0])
def test_a_pressure_at_or_below_zero_is_underrange(fake, curr):
    """Near the bottom of the range the noise takes the current, and the pressure,
    to zero or below: no pressure is <= 0, so the frame says "Underrange" and gives no
    value. The (negative) current is still reported as measured."""
    fake.state.update(outp=1, sens=2.7e4, curr=curr)
    dev = _device(fake)
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == STATUS_UNDERRANGE
    assert status_text(st) == "Underrange"
    cv, cst = _read(dev, "current")
    assert cst == 0 and cv == pytest.approx(curr, abs=1e-30)


def test_the_instruments_under_range_flag_stays_a_fault_with_the_hv_on(fake):
    """ST_UNDERRANGE is a current below NEGATIVE full scale: an instrument fault,
    not a low pressure. Its flag is checked before the <= 0 rule, so with the HV on
    it stays a failed reading (1), never "Underrange"."""
    fake.state.update(outp=1, sens=2.7e4, curr=-2e-3, status=mod.ST_UNDERRANGE)
    dev = _device(fake)
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == 1


def test_with_the_hv_on_a_positive_pressure_is_reported(fake):
    fake.state.update(outp=1, sens=2.7e4, curr=8.9e-8)
    dev = _device(fake)
    assert _read(dev, "pressure") == (pytest.approx(8.9e-8 * 2.7e4), 0)


def test_with_the_hv_on_and_no_sensitivity_the_pressure_stays_an_honest_nan(fake):
    fake.state.update(outp=1, sens=0.0)
    dev = _device(fake)
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == 0


def test_the_pressure_follows_the_hv_bit_of_the_same_frame(fake):
    """HV switched off on the front panel: the next frame says so, and its pressure
    is "Sensor off" — the status bit and the value come from one MEAS? instant."""
    fake.state.update(outp=1, sens=2.7e4, curr=8.9e-8)
    dev = _device(fake)
    assert _read(dev, "pressure")[1] == 0
    fake.state["outp"] = 0
    dev._meas = None                           # the next poll's fresh MEAS?
    v, st = _read(dev, "pressure")
    assert math.isnan(v) and st == STATUS_SENSOR_OFF
    fake.state["outp"] = 1
    dev._meas = None
    assert _read(dev, "pressure") == (pytest.approx(8.9e-8 * 2.7e4), 0)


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


def test_setting_the_sensitivity_stores_it_to_eeprom(fake):
    """Set, read back, check the record and the identity block, store, verify the stored
    copy — and the option shows the instrument's value."""
    dev = _device(fake)
    start = len(fake.parsed)
    dev.set_option("pump_sens", "1.763e-2")
    assert fake.parsed[start:] == ["CONF:PUMP:SENS 0.01763", "CONF:PUMP:SENS?", "CAL?",
                                   "*TST?", "CAL:STOR", "*TST?"]
    assert fake.eeprom["pump_sens"] == pytest.approx(0.01763)
    assert fake.eeprom["offset"] == 8123 and fake.eeprom["date"] == "2026-06-30"
    assert dev._option_values["pump_sens"] == "0.01763"


def test_setting_the_filter_stores_it_to_eeprom(fake):
    dev = _device(fake)
    start = len(fake.parsed)
    dev.set_option("filter", "8")
    assert fake.parsed[start:] == ["CONF:FILT 8", "CONF:FILT?", "CAL?", "*TST?", "CAL:STOR",
                                   "*TST?"]
    assert fake.eeprom["filt"] == 8
    assert dev._option_values["filter"] == "8"


@pytest.mark.parametrize("record", [
    DEFAULTS,                                            # blank/corrupt at power-on, CAL:DEF
    {"date": ""},                                        # a fit, but never commissioned
])
@pytest.mark.parametrize("key, text, ram", [
    ("pump_sens", "0.01763", ("sens", 0.01763)),
    ("filter", "8", ("filt", 8)),
])
def test_store_is_refused_while_the_record_holds_defaults(fake, record, key, text, ram):
    """CAL:STOR writes the whole RAM record: with a default calibration in RAM it would
    make the loss permanent, so it is refused — the setting stays live in RAM only and
    the option shows it."""
    dev = _device(fake)
    fake.cal.update(record)
    with pytest.raises(mod.LSA31NotStored, match="factory defaults"):
        dev.set_option(key, text)
    assert "CAL:STOR" not in fake.parsed and fake.eeprom is None
    assert fake.state[ram[0]] == pytest.approx(ram[1])   # applied: live in RAM
    assert dev._option_values[key] == text                # …and shown as the instrument's


@pytest.mark.parametrize("key, text, drift, shown", [
    ("pump_sens", "0.01763", {"sens": 0.02}, "0.02"),
    ("filter", "8", {"filt": 4}, "4"),
])
def test_a_read_back_mismatch_is_an_error_and_nothing_is_stored(fake, key, text, drift,
                                                                 shown):
    """The instrument holds another value than the one sent: raised before CAL:STOR,
    so only RAM changed, and the option shows the instrument's real value."""
    dev = _device(fake)
    fake.after_set = lambda: fake.state.update(drift)
    with pytest.raises(LSA31Error, match=f"reads back {shown}"):
        dev.set_option(key, text)
    assert "CAL:STOR" not in fake.parsed and fake.eeprom is None
    assert dev._option_values[key] == shown


def test_a_garbled_sensitivity_is_never_stored(fake):
    """A digit garbled on the line that strtod still reads ('0.0176s' is 0.0176)."""
    dev = _device(fake)
    fake.garble = lambda line: line[:-1] + "s" if line.startswith("CONF:PUMP:SENS ") else line
    with pytest.raises(LSA31Error, match="reads back 0.0176 mbar/A, not the 0.01763"):
        dev.set_option("pump_sens", "0.01763")
    assert "CAL:STOR" not in fake.parsed and fake.eeprom is None
    assert dev._option_values["pump_sens"] == "0.0176"     # what the instrument holds


def test_a_corrupt_stored_record_is_reported(fake):
    dev = _device(fake)
    fake.after_store = lambda: setattr(fake, "tst", mod.TST_CAL_CORRUPT)
    with pytest.raises(LSA31Error, match="bit 1"):
        dev.set_option("pump_sens", "0.01763")


def test_store_is_refused_while_the_identity_block_is_corrupt(fake):
    """CAL:STOR also writes the identity block from RAM, which holds a blank identity
    while the stored one is corrupt (*TST? bit 0): storing would make that permanent."""
    dev = _device(fake)
    fake.tst = mod.TST_ID_CORRUPT
    with pytest.raises(mod.LSA31NotStored, match="identity block"):
        dev.set_option("pump_sens", "0.01763")
    assert "CAL:STOR" not in fake.parsed and fake.eeprom is None
    assert dev._option_values["pump_sens"] == "0.01763"   # applied: live in RAM


def test_an_unpaired_pump_reads_as_not_set(fake):
    """The firmware's 0 means no pump: the option is empty, not '0'. A '0' (what the
    option used to show, so older projects hold it) sets nothing: the option shows
    the instrument's value, paired or not, without an error."""
    dev = _device(fake)
    assert dev._option_values["pump_sens"] == ""
    start = len(fake.parsed)
    dev.set_option("pump_sens", "0")
    assert fake.parsed[start:] == ["CONF:PUMP:SENS?"]
    assert dev._option_values["pump_sens"] == ""
    dev.set_option("pump_sens", "0.01763")
    start = len(fake.parsed)
    dev.set_option("pump_sens", "0")
    assert fake.parsed[start:] == ["CONF:PUMP:SENS?"]
    assert fake.state["sens"] == pytest.approx(0.01763)
    assert dev._option_values["pump_sens"] == "0.01763"


@pytest.mark.parametrize("key, held", [("pump_sens", "0.01763"), ("filter", "8")])
def test_clearing_an_option_leaves_the_instrument_and_shows_its_value(fake, key, held):
    """Empty text does not unpair the pump (or empty the window): nothing is sent and
    the option keeps showing what the instrument holds."""
    dev = _device(fake)
    dev.set_option(key, held)
    start, stored = len(fake.parsed), dict(fake.eeprom)
    dev.set_option(key, "")
    assert all(c.endswith("?") for c in fake.parsed[start:])   # queries only
    assert dev._option_values[key] == held and fake.eeprom == stored


@pytest.mark.parametrize("key, text, shown", [
    ("pump_sens", "fast", ""), ("pump_sens", "-1", ""), ("pump_sens", "nan", ""),
    ("pump_sens", "1e39", ""), ("pump_sens", "1.76e-42", ""), ("filter", "eight", "4"),
    ("filter", "8.0", "4"),
])
def test_bad_option_text_is_a_clear_error_and_sends_nothing(fake, key, text, shown):
    dev = _device(fake)
    start = len(fake.parsed)
    with pytest.raises(LSA31Error,
                       match="not a number|not a whole number|finite number > 0|out of range"):
        dev.set_option(key, text)
    assert not [c for c in fake.parsed[start:] if not c.endswith("?")]   # queries only
    assert dev._option_values[key] == shown and fake.eeprom is None


# -- session restore (app start, project switch, layout open, hub restore) ------------ #

@pytest.mark.parametrize("saved", ["0.02", "0", "", "fast"])
def test_a_restore_keeps_the_sensitivity_the_instrument_holds(fake, saved):
    """A stale project (or one shared through hub sync) never replaces the value set
    and stored on the unit, and a restore never stores."""
    fake.state["sens"] = _f32(0.01763)                    # loaded from EEPROM at power-on
    dev = _device(fake)
    start = len(fake.parsed)
    dev.restore_option("pump_sens", saved)
    assert fake.parsed[start:] == ["CONF:PUMP:SENS?"]
    assert fake.state["sens"] == pytest.approx(0.01763) and fake.eeprom is None
    assert dev._option_values["pump_sens"] == "0.01763"


def test_a_restore_keeps_the_window_the_instrument_holds(fake):
    dev = _device(fake)
    start = len(fake.parsed)
    dev.restore_option("filter", "8")
    assert fake.parsed[start:] == ["CONF:FILT?"]
    assert fake.state["filt"] == 4 and dev._option_values["filter"] == "4"


def test_a_restore_fills_a_missing_sensitivity_in_ram_only(fake):
    """No pump paired on the unit: the session's sensitivity is applied and read back,
    as every restore did before settings were stored, but not stored."""
    dev = _device(fake)
    start = len(fake.parsed)
    dev.restore_option("pump_sens", "0.01763")
    assert fake.parsed[start:] == ["CONF:PUMP:SENS?", "CONF:PUMP:SENS 0.01763",
                                   "CONF:PUMP:SENS?"]
    assert fake.state["sens"] == pytest.approx(0.01763) and fake.eeprom is None
    assert dev._option_values["pump_sens"] == "0.01763"
    fake.state["sens"] = 0.0                              # unpaired again
    with pytest.raises(LSA31Error, match="out of range"):
        dev.restore_option("pump_sens", "1e39")
    assert fake.state["sens"] == 0.0 and dev._option_values["pump_sens"] == ""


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
    assert not others_kept_away("/dev/ttyACM0")       # a busy port is no find
    assert [d.instance_id for d in LSA31Device.discover()] == ["lsa31:LSA31-000042"]
    assert others_kept_away("/dev/ttyACM0")
