"""Ferrovac LSC controller driver: the dependency-free LSC controller plus the
self-describing BaseDevice wrapper, exercised against a fake serial port that
emulates the instrument's line protocol (1,050,000/LF, demux by first byte) —
no hardware. Protocol reference: lsc-firmware docs/programming-manual.md (DRAFT)."""
import json
import math
import threading
import time

import pytest

pytest.importorskip("serial")

from port_looks import others_kept_away  # noqa: E402

import ferrodac.devices.lsc as mod  # noqa: E402
from ferrodac.devices.lsc import (  # noqa: E402
    LSC,
    LSCDevice,
    LSCError,
    Ask,
    Done,
    Event,
    ProbeResult,
    StreamFrame,
    _parse_idn,
    _sink_from_schema,
    probe_port,
)
from ferrodac.core.device import Modality, SinkKind  # noqa: E402
from ferrodac.core.interaction import ACKNOWLEDGE, CHOICE, CONFIRM  # noqa: E402
from ferrodac.core.tag import ORIGIN_DEVICE  # noqa: E402

IDN = "Ferrovac,LSC,0001,demo-0.1,LSCIAKTHFIHELIOS"

# The self-describing schema (manual §4), the wire contract the driver builds on.
SCHEMA = {
    "idn": IDN,
    "sources": [
        {"id": "p_loadlock", "name": "Load Lock Gauge", "unit": "mbar",
         "dtype": "f32", "log": True},
        {"id": "gv_fib", "name": "FIB Gate Valve", "unit": "", "dtype": "bool"},
        {"id": "pump", "name": "Scroll Pump", "unit": "", "dtype": "bool"},
        {"id": "fib_state", "name": "FIB Request", "unit": "", "dtype": "enum",
         "options": ["idle", "requested", "accepted", "timeout"]},
    ],
    "sinks": [
        {"id": "vent", "name": "Vent Valve", "kind": "toggle"},
        {"id": "rough", "name": "Roughing Line Valve", "kind": "toggle"},
        {"id": "gv_fib", "name": "FIB Gate Valve", "kind": "toggle"},
        {"id": "pump", "name": "Scroll Pump", "kind": "toggle"},
        {"id": "fib_xfer", "name": "FIB Transfer", "kind": "action"},
    ],
}


class FakeSerial:
    """Minimal LSC emulator: line-oriented ASCII, LF-terminated, demux by first
    byte. Replies are buffered; ``inject`` pushes an unsolicited ``#``/``!`` line
    so tests can drive the interleave/demux path."""

    KNOWN_SINKS = {"vent", "rough", "gv_fib", "pump", "fib_xfer"}

    def __init__(self, *a, idn=IDN, **k):
        self.schema = json.loads(json.dumps(SCHEMA))     # deep copy
        self.order = [s["id"] for s in self.schema["sources"]]
        self.meas = {"p_loadlock": 8.4e-07, "gv_fib": 1, "pump": 1,
                     "fib_state": "idle"}
        self.sink_state = {"vent": 0, "rough": 0, "gv_fib": 1, "pump": 1}
        self._idn = idn
        self._buf = bytearray()
        self.meas_count = 0
        self.streaming = False
        self.refuse = False                              # toggle → ERR,4
        self.is_open = True
        self.commands = []                               # every line the host sent (for asserts)
        self.drop_next_reply = False                     # simulate a device that misses one reply
        self.idn_fail = 0                                # first N *IDN? return ERR (first-connect #9)
        self.responded = []                              # every RESPOND line the host sent (§8 asserts)
        self.reannounce = []                             # extra ?ASK lines PROMPTS? re-emits (§8)
        self.no_prompts = False                          # simulate firmware without the PROMPTS? verb
        self._lock = threading.Lock()                    # _buf is touched by the reader thread too

    # -- pyserial surface the controller touches --
    def reset_input_buffer(self):
        with self._lock:
            self._buf = bytearray()

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def write(self, data: bytes):
        line = data.decode().strip()
        resps = self._respond(line)                      # mutates state, not _buf
        with self._lock:
            for resp in resps:
                self._buf += (resp + "\n").encode()
        return len(data)

    def read_until(self, term=b"\n"):
        with self._lock:
            idx = self._buf.find(term)
            if idx == -1:
                return b""                               # timeout (no full line)
            end = idx + len(term)
            out = bytes(self._buf[:end])
            del self._buf[:end]
            return out

    def inject(self, text: str):
        """Push an unsolicited device→host line (event/stream frame)."""
        with self._lock:
            self._buf += (text + "\n").encode()

    # -- the instrument --
    @staticmethod
    def _fmt(v):
        if isinstance(v, str):
            return v
        if isinstance(v, float):
            return "nan" if math.isnan(v) else f"{v:g}"
        return str(v)                                    # int / bool → 0/1

    def _respond(self, line: str):
        self.commands.append(line)                       # record for write-path assertions
        if self.drop_next_reply:                         # device misses this reply → host times out
            self.drop_next_reply = False
            return []
        up = line.upper()
        if up == "*IDN?":
            if self.idn_fail > 0:                        # first-connect transient / leftover (#9)
                self.idn_fail -= 1
                return ['=ERR,1,"Unknown command"']
            return ["=" + self._idn]
        if up == "DESCRIBE?":
            return ["=" + json.dumps(self.schema)]
        if up == "MEAS?":
            self.meas_count += 1
            return ["=" + ",".join(self._fmt(self.meas[k]) for k in self.order)]
        if up == "STREAM OFF":
            self.streaming = False
            return ["=OK"]
        if up.startswith("STREAM "):
            self.streaming = True
            return ["=OK"]
        if up == "PROMPTS?":                              # re-announce any open prompt (§8)
            if self.no_prompts:                          # older firmware without the verb
                return ['=ERR,1,"Unknown command"']
            return ["=OK"] + list(self.reannounce)
        if up.startswith("RESPOND"):                     # host answers a prompt (§8)
            self.responded.append(line)                  # e.g. "RESPOND 7 0"
            return ["=OK"]
        if ":" in line:
            left, right = line.split(":", 1)
            sink = left.strip().lower()
            body = right.strip()
            if body.upper() == "STATE?":
                if sink in self.sink_state:
                    return ["=" + str(self.sink_state[sink])]
                return ['=ERR,2,"No such state"']
            if sink not in self.KNOWN_SINKS:
                return ['=ERR,2,"Unknown sink"']
            parts = body.split(None, 1)
            verb = parts[0].upper()
            if verb in ("ON", "OPEN", "OFF", "CLOSE"):
                if self.refuse:
                    return ['=ERR,4,"Command refused"']
                self.sink_state[sink] = 1 if verb in ("ON", "OPEN") else 0
                return ["=OK"]
            if verb in ("DO", "SET"):
                return ["=OK"]
            return ['=ERR,3,"Unknown verb"']
        return ['=ERR,1,"Unknown command"']


@pytest.fixture
def fake(monkeypatch):
    """Route LSC.open at a FakeSerial; yields the shared instance and, on teardown,
    disconnects any LSCDevice built via _device() so its reader thread stops (and the
    shared _active_ports/_cache class state is left clean between tests)."""
    fs = FakeSerial()
    fs.devices = []                                      # LSCDevices to tear down
    monkeypatch.setattr(mod.serial, "Serial", lambda *a, **k: fs)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    import ferrodac.core.serial_connect as sc           # the handshake helper's own settle sleep
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    yield fs
    for d in fs.devices:
        try:
            d._disconnect()
        except Exception:
            pass


def _spin(cond, timeout=2.0, interval=0.005):
    """Wait for cond() to become truthy (the reader thread delivers asynchronously).
    Uses a real Event.wait — time.sleep is monkeypatched to a no-op in these tests."""
    ev = threading.Event()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        ev.wait(interval)
    return bool(cond())


# -- controller: link + identity --------------------------------------------- #

def test_baud_default_and_1200_rejected():
    assert LSC("/dev/ttyUSB0").baud == 1050000
    with pytest.raises(LSCError, match="bootloader"):
        LSC("/dev/ttyUSB0", baud=1200)


def test_idn_and_parse(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        assert lsc.idn() == IDN
    assert _parse_idn(IDN) == ("0001", "demo-0.1", "LSCIAKTHFIHELIOS")
    assert _parse_idn("Ferrovac,LSA3.1,x,y,z") is None    # wrong model
    assert _parse_idn("Ferrovac,LSC,0001,demo-0.1") is None  # too few fields
    assert _parse_idn("garbage") is None


# -- controller: DESCRIBE / MEAS --------------------------------------------- #

def test_describe_returns_sources_and_sinks_in_order(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        d = lsc.describe()
    assert [s["id"] for s in d["sources"]] == \
        ["p_loadlock", "gv_fib", "pump", "fib_state"]
    assert [s["id"] for s in d["sinks"]] == \
        ["vent", "rough", "gv_fib", "pump", "fib_xfer"]


def test_meas_positional_mapping_and_types(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        m = lsc.meas()                                    # auto-describes first
    assert m["p_loadlock"] == pytest.approx(8.4e-07)
    assert isinstance(m["p_loadlock"], float)
    assert m["gv_fib"] == 1 and isinstance(m["gv_fib"], int)   # bool → 0/1
    assert m["fib_state"] == "idle"                       # enum → option string


def test_meas_nan_is_honoured(fake):
    fake.meas["p_loadlock"] = float("nan")                # invalid / unavailable
    with LSC("/dev/ttyUSB0") as lsc:
        m = lsc.meas()
    assert math.isnan(m["p_loadlock"])


def test_meas_arity_mismatch_raises(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        lsc.describe()
        fake.order = ["p_loadlock", "gv_fib"]             # instrument drops fields
        with pytest.raises(LSCError, match="arity"):
            lsc.meas()


# -- controller: control verbs ----------------------------------------------- #

def test_command_ok_and_err_parsing(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        assert lsc.command("vent", "ON") == "OK"
        assert fake.sink_state["vent"] == 1
        with pytest.raises(LSCError) as ei:
            lsc.command("bogus", "DO")                    # =ERR,2,"Unknown sink"
        assert ei.value.code == 2


def test_command_setpoint_passes_arg(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        assert lsc.command("pump", "SET", 3) == "OK"
    assert "pump:SET 3" in fake.commands                  # the arg actually went on the wire


def test_stream_on_off(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        assert lsc.stream(100) == "OK"
        assert fake.streaming is True
        assert lsc.stream_off() == "OK"
        assert fake.streaming is False


# -- controller: demux (=/#/!) ----------------------------------------------- #

def test_read_message_classifies_by_prefix(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        lsc.describe()
        fake.inject("#142530,8.4e-07,1,1,idle")
        frame = lsc.read_message()
        assert isinstance(frame, StreamFrame)
        assert frame.ms == 142530
        assert frame.values["p_loadlock"] == pytest.approx(8.4e-07)
        assert frame.values["gv_fib"] == 1
        assert frame.values["fib_state"] == "idle"

        fake.inject("!EVT,100,leak,chamber A")
        evt = lsc.read_message()
        assert isinstance(evt, Event)
        assert (evt.ms, evt.kind, evt.detail) == (100, "leak", "chamber A")


def test_event_before_reply_is_surfaced_and_reply_still_returned(fake):
    """A pending '=' reply is taken as the next '=' line while interleaved '!'
    events are surfaced via the callback — the demux contract (manual §2)."""
    events = []
    with LSC("/dev/ttyUSB0", on_event=events.append) as lsc:
        lsc.describe()
        fake.inject("!EVT,142530,gv-open,FIB Gate Valve")   # arrives before reply
        m = lsc.meas()
        assert m["p_loadlock"] == pytest.approx(8.4e-07)     # reply still parsed
    assert len(events) == 1
    assert events[0].kind == "gv-open" and events[0].ms == 142530
    assert events[0].detail == "FIB Gate Valve"


# -- discovery ---------------------------------------------------------------- #

def test_probe_port_identifies_reads_schema_and_closes(fake):
    res = probe_port("/dev/ttyUSB0")
    assert res is not None
    assert res.serial == "0001" and res.firmware == "demo-0.1"
    assert res.product == "LSCIAKTHFIHELIOS"
    assert [s["id"] for s in res.schema["sources"]][0] == "p_loadlock"
    assert not fake.is_open                                # probe never holds the port


# -- BaseDevice wrapper: self-describing construction ------------------------ #

def _device(fake) -> LSCDevice:
    dev = LSCDevice(ProbeResult(port="/dev/ttyUSB0", serial="0001",
                                firmware="demo-0.1", product="LSCIAKTHFIHELIOS",
                                schema=json.loads(json.dumps(SCHEMA))))
    dev._connect()                                       # starts the background reader thread
    fake.devices.append(dev)                             # → disconnected on fixture teardown
    return dev


def _read(dev, sid):
    src = next(s for s in dev._sources if s.id == sid)
    return dev._read(src)


def test_device_builds_sources_dynamically_from_schema(fake):
    dev = _device(fake)
    by_id = {s.id: s for s in dev._sources}
    assert set(by_id) == {"p_loadlock", "gv_fib", "pump", "fib_state"}
    assert by_id["p_loadlock"].modality == Modality.SCALAR      # f32 → scalar
    assert by_id["p_loadlock"].prefer_log is True              # from "log": true
    assert by_id["gv_fib"].modality == Modality.STATUS         # bool → status
    assert by_id["fib_state"].modality == Modality.STATUS      # enum → status


def test_device_builds_sinks_dynamically_from_schema(fake):
    dev = _device(fake)
    by_id = {s.id: s for s in dev._sinks}
    assert by_id["vent"].kind == SinkKind.TOGGLE
    assert by_id["fib_xfer"].kind == SinkKind.ACTION


def test_sink_mapping_covers_setpoint_and_enum():
    sp = _sink_from_schema({"id": "bias", "name": "Bias", "kind": "setpoint",
                            "min": 0.0, "max": 5.0, "unit": "V"})
    assert sp.kind == SinkKind.SETPOINT
    assert sp.params[0].minimum == 0.0 and sp.params[0].maximum == 5.0
    en = _sink_from_schema({"id": "mode", "name": "Mode", "kind": "enum",
                            "options": ["a", "b", "c"]})
    assert en.kind == SinkKind.ENUM
    assert en.params[0].options == ("a", "b", "c")


# -- BaseDevice wrapper: data plane ------------------------------------------ #

def test_device_reads_all_sources_from_one_meas(fake):
    dev = _device(fake)
    fake.meas_count = 0
    values = {sid: _read(dev, sid)
              for sid in ("p_loadlock", "gv_fib", "pump", "fib_state")}
    assert fake.meas_count == 1                            # ONE MEAS? served the cycle
    assert values["p_loadlock"] == (pytest.approx(8.4e-07), 0)
    assert values["gv_fib"] == (pytest.approx(1.0), 0)     # bool → 1.0
    assert values["fib_state"] == (pytest.approx(0.0), 0)  # enum "idle" → index 0


def test_device_enum_unknown_option_is_bad(fake):
    fake.meas["fib_state"] = "nan"                         # unavailable enum
    dev = _device(fake)
    v, st = _read(dev, "fib_state")
    assert math.isnan(v) and st == 1


def test_device_seeds_sink_values_from_real_state(fake):
    fake.sink_state = {"vent": 0, "rough": 0, "gv_fib": 1, "pump": 1}
    dev = _device(fake)
    assert dev._sink_values["pump"] is True                # seeded from :STATE?
    assert dev._sink_values["vent"] is False


# -- BaseDevice wrapper: control --------------------------------------------- #

def test_device_write_toggle_sends_command(fake):
    dev = _device(fake)
    sink = next(s for s in dev._sinks if s.id == "vent")
    dev._write(sink, True)
    assert fake.sink_state["vent"] == 1
    dev._write(sink, False)
    assert fake.sink_state["vent"] == 0


def test_device_refused_write_raises_never_silent(fake):
    dev = _device(fake)
    fake.refuse = True
    sink = next(s for s in dev._sinks if s.id == "vent")
    with pytest.raises(LSCError, match="error 4"):
        dev._write(sink, True)


# -- BaseDevice wrapper: events → device-origin tags ------------------------- #

def test_event_becomes_device_origin_tag(fake):
    dev = _device(fake)
    tags = []
    dev.set_tag_sink(tags.append)
    fake.inject("!EVT,142760,fib-request,FIB")            # reader thread delivers it
    assert _spin(lambda: len(tags) == 1)
    tag = tags[0]
    assert tag.kind == "fib-request"
    assert tag.origin_kind == ORIGIN_DEVICE
    assert tag.origin_id == dev.data_id
    assert tag.payload["ms_since_boot"] == 142760


def test_leak_event_maps_to_critical_severity(fake):
    dev = _device(fake)
    tags = []
    dev.set_tag_sink(tags.append)
    fake.inject("!EVT,999,leak,chamber")
    assert _spin(lambda: len(tags) == 1)
    assert tags[0].severity == "critical"


@pytest.mark.parametrize("kind, detail, expected", [
    ("vent-close", "Vent Valve", "Vent Valve closed"),      # issue #8: name the transition,
    ("pump-on", "Scroll Pump", "Scroll Pump on"),           # not just the actuator
    ("gv-open", "FIB Gate Valve", "FIB Gate Valve opened"),
])
def test_event_tag_label_names_the_transition(fake, kind, detail, expected):
    """The tag label composes actuator + action so the timeline reads 'Vent Valve
    closed', not 'Vent Valve' (issue #8). The action suffix is parsed off the kind
    slug generically — no per-actuator table."""
    dev = _device(fake)
    tags = []
    dev.set_tag_sink(tags.append)
    fake.inject(f"!EVT,1000,{kind},{detail}")
    assert _spin(lambda: len(tags) == 1)
    assert tags[0].label == expected
    assert tags[0].kind == kind                             # kind still the raw slug


def test_event_tag_label_falls_back_when_detail_empty(fake):
    """An unknown action suffix or a missing actuator name degrades to the raw kind,
    so the label is never worse than the old `detail or kind` behaviour (issue #8)."""
    dev = _device(fake)
    tags = []
    dev.set_tag_sink(tags.append)
    fake.inject("!EVT,1000,fib-timeout,")                   # no detail → old behaviour: the kind
    assert _spin(lambda: len(tags) == 1)
    assert tags[0].label == "fib-timeout"                   # not a leading-space " fib-timeout"


def test_event_delivered_without_any_poll(fake):
    """The fix for #4: an idle, never-polled device still delivers a front-panel event as
    a tag in real time — the reader thread surfaces it independent of MEAS?/_read."""
    dev = _device(fake)
    tags = []
    dev.set_tag_sink(tags.append)
    assert fake.meas_count == 0                           # nothing has polled the device
    fake.inject("!EVT,5000,vent-close,Vent Valve")        # a physical button press
    assert _spin(lambda: len(tags) == 1)                  # …becomes a tag with no poll at all
    assert fake.meas_count == 0
    assert tags[0].kind == "vent-close" and tags[0].origin_kind == ORIGIN_DEVICE


# -- fixes: platform dtype, robustness, resync, ERR-match -------------------- #

def test_source_dtype_is_platform_float_for_enum_and_i32():
    """enum/i32 sources carry a FLOAT on the data plane, so their ferroDAC dtype must be
    a recognized one ("float"), NOT "str"/"int" — otherwise the router drops the channel
    from curation/export/charts. bool stays "bool" (a recognized dtype)."""
    en = mod._source_from_schema({"id": "st", "name": "State", "dtype": "enum",
                                  "options": ["a", "b"]})
    assert en.dtype == "float" and en.modality == Modality.STATUS
    i32 = mod._source_from_schema({"id": "n", "name": "Count", "dtype": "i32"})
    assert i32.dtype == "float" and i32.modality == Modality.SCALAR
    bl = mod._source_from_schema({"id": "b", "name": "On", "dtype": "bool"})
    assert bl.dtype == "bool"


def test_malformed_meas_value_is_nan_not_crash(fake):
    """A garbage (non-numeric, non-'nan') MEAS field maps to NaN, never a bare
    ValueError out of meas() — _convert is total (mirrors the invalid→nan contract)."""
    fake.meas["p_loadlock"] = "OL"                        # sensor overrange token, not a number
    with LSC("/dev/ttyUSB0") as lsc:
        m = lsc.meas()
    assert math.isnan(m["p_loadlock"])


def test_malformed_stream_frame_does_not_raise_out_of_command(fake):
    """A malformed '#' frame interleaved before a reply must NOT raise a bare ValueError
    out of the in-flight command — its bad value maps to NaN and the reply still returns."""
    frames = []
    with LSC("/dev/ttyUSB0", on_stream=frames.append) as lsc:
        lsc.describe()
        fake.inject("#5000,OL,1,1,idle")                  # arity-ok but first field is garbage
        m = lsc.meas()
        assert m["p_loadlock"] == pytest.approx(8.4e-07)  # reply still parsed
    assert len(frames) == 1 and math.isnan(frames[0].values["p_loadlock"])


def test_device_enum_value_not_in_options_is_bad(fake):
    """An enum reading whose string is NOT one of the options → (nan,1) via the
    opts.index branch (distinct from the 'nan' sentinel branch)."""
    fake.meas["fib_state"] = "surprise"                   # a real string, not in options, not nan
    dev = _device(fake)
    v, st = _read(dev, "fib_state")
    assert math.isnan(v) and st == 1


def test_reply_beginning_ERR_but_not_an_error_is_data(fake, monkeypatch):
    """A value that merely begins with 'ERR' (e.g. an enum state 'ERR_LEAK') is DATA,
    not an instrument error — only 'ERR,'/'ERR' is an error (aligns with lsa31)."""
    with LSC("/dev/ttyUSB0") as lsc:
        monkeypatch.setattr(lsc, "_await_reply", lambda: "ERR_LEAK")
        assert lsc.command("fib_state", "STATE?") == "ERR_LEAK"     # returned as data
        monkeypatch.setattr(lsc, "_await_reply", lambda: 'ERR,4,"refused"')
        with pytest.raises(LSCError) as ei:
            lsc.command("vent", "ON")
        assert ei.value.code == 4                          # a real =ERR still raises


def test_timeout_desyncs_and_next_send_resyncs(fake):
    """A reply timeout flags the link desynced; the next send discards any late/stale
    reply first, so a command can never read the PREVIOUS command's reply."""
    with LSC("/dev/ttyUSB0") as lsc:
        fake._buf = bytearray()                           # nothing to read → timeout
        with pytest.raises(LSCError, match="timeout"):
            lsc._await_reply()
        assert lsc._desynced is True
        fake._buf = bytearray(b"=STALE\n")                # a late reply from the timed-out cmd
        lsc._send("MEAS?")                                # resync: flush stale, then send
        assert lsc._desynced is False
        assert b"STALE" not in fake._buf                  # stale reply discarded…
        assert fake._buf.startswith(b"=")                 # …only the fresh MEAS? reply remains


def test_a_board_that_keeps_printing_does_not_hold_up_discovery(fake, monkeypatch):
    """Every other line started the wait for the reply again: a USB board that prints ten
    lines a second kept the probe, and so the discovery of all devices, for 2000 s."""
    from faults import fake_clock
    clock = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clock.advance)

    def printing(term=b"\n"):
        clock.advance(0.1)
        return b"loop: 23.5 C\r\n"
    monkeypatch.setattr(fake, "read_until", printing)
    began = clock()
    assert mod.probe_port("/dev/ttyACM0") is None
    assert clock() - began < 6


def test_lines_before_the_reply_are_skipped(fake):
    with LSC("/dev/ttyUSB0") as lsc:
        lsc.describe()
        for i in range(300):
            fake.inject(f"#{i},1,2,3,4")
        assert lsc.meas()["p_loadlock"] == pytest.approx(8.4e-07)


def test_query_err_surface_raises_with_code(fake):
    """describe/meas/state/stream errors surface as LSCError with the parsed code."""
    with LSC("/dev/ttyUSB0") as lsc:
        lsc.describe()
        with pytest.raises(LSCError) as ei:
            lsc.state("nonexistent")                       # =ERR,2,"No such state"
        assert ei.value.code == 2


def test_first_connect_retries_past_a_transient_idn_err(fake):
    """A first *IDN? that returns ERR (a first-write-after-open transient / a device-side
    partial-line leftover) no longer fails the connect — the shared handshake retries past
    it, so no remove/re-add is needed (issue #9)."""
    fake.idn_fail = 1
    assert probe_port("/dev/ttyUSB0") is not None        # discovery recovers past the ERR
    fake.idn_fail = 1
    dev = _device(fake)                                  # …and so does _connect
    assert dev._lsc is not None and dev._firmware == "demo-0.1"


def test_warmup_writes_lone_terminator_before_first_idn(fake):
    """The handshake sends a lone terminator (flushing the instrument parser) before the
    first *IDN? (issue #9)."""
    probe_port("/dev/ttyUSB0")
    assert "" in fake.commands                           # a blank line went out…
    assert fake.commands.index("") < fake.commands.index("*IDN?")   # …before the first *IDN?


def test_first_connect_all_retries_fail_behaves_as_today(fake):
    """When every *IDN? fails, discovery returns None and _connect raises + leaves the port
    clean — exactly as before the retry helper (issue #9, never-worse)."""
    from ferrodac.core.serial_arbiter import PORTS_IN_USE
    fake.idn_fail = 99
    assert probe_port("/dev/ttyUSB0") is None
    fake.idn_fail = 99
    dev = LSCDevice(ProbeResult(port="/dev/ttyUSB0", serial="0001", firmware="d",
                                product="P", schema=json.loads(json.dumps(SCHEMA))))
    with pytest.raises(RuntimeError, match="not an LSC"):
        dev._connect()
    assert "/dev/ttyUSB0" not in PORTS_IN_USE            # arbiter untouched on failure


def test_lsc_is_reconnectable():
    assert LSCDevice.reconnectable is True                    # opts into the supervisor (#10)


def test_reader_flags_link_down_and_stops_on_a_hard_error(fake):
    """A HARD serial error (device unplugged / re-enumerated) makes the reader set link_down
    and STOP — instead of spinning a dead FD forever (issue #10)."""
    import serial
    lsc = LSC("/dev/ttyUSB0", timeout=0.05)
    lsc.open()
    lsc.start_reader()
    try:
        fake.read_until = lambda *a, **k: (_ for _ in ()).throw(serial.SerialException("gone"))
        assert _spin(lambda: lsc.link_down, timeout=2.0)      # the reader flagged the drop…
        assert _spin(lambda: not lsc._reader.is_alive())      # …and its thread exited (no spin)
    finally:
        lsc.stop_reader()


def test_link_healthy_reports_dead_on_hard_error_or_repeated_meas_fail(fake):
    """_link_healthy() → False on a hard link-down OR after LINK_DEAD_AFTER MEAS? transport
    failures — the transport-failure signal the supervisor keys on, never a value (issue #10)."""
    dev = _device(fake)
    assert dev._link_healthy() is True                        # freshly connected
    dev._lsc._link_down.set()
    assert dev._link_healthy() is False                       # hard link-down
    dev._lsc._link_down.clear()
    dev._xport_fails = mod.LINK_DEAD_AFTER
    assert dev._link_healthy() is False                       # quiet drop (repeated MEAS? fails)
    dev._xport_fails = 0
    assert dev._link_healthy() is True                        # recovered


def test_reader_hard_resyncs_after_timeout(fake):
    """SAFETY (concurrency review): after a reader-mode command times out, its LATE reply
    must not be read by the NEXT command — otherwise a refused write could look accepted.
    The hard resync (stop→flush buffer+queue→restart reader) drops the stale reply."""
    lsc = LSC("/dev/ttyUSB0", timeout=0.1)               # short timeout → fast test
    lsc.open()
    lsc.describe()                                        # synchronous handshake (reader off)
    lsc.start_reader()
    try:
        fake.drop_next_reply = True                      # the device misses this command's reply
        with pytest.raises(LSCError, match="timeout"):
            lsc.command("vent", "ON")                    # → times out, flags a resync
        fake.inject("=OK")                               # the missed reply arrives LATE (stale)
        m = lsc.meas()                                   # the NEXT command hard-resyncs first…
        assert "p_loadlock" in m and "fib_state" in m    # …and reads ITS OWN MEAS reply, not "=OK"
    finally:
        lsc.close()


def test_stale_fragment_dropped_on_reader_restart(fake):
    """A read that timed out mid-line leaves its fragment in _rx_partial. The hard resync
    flushes the host buffer, so that fragment's tail is gone; the fragment must go too, or
    it is stitched onto the NEXT reply ('=1.23,4.' + '=ERR,4,...' reads as a value) and a
    refused write looks accepted (devices-F13)."""
    dev = _device(fake)
    dev._lsc._rx_partial = b"=1.23,4."                   # a cut reply from before the timeout
    dev._lsc._resync_needed = True                       # → the next command restarts the reader
    fake.refuse = True
    with pytest.raises(LSCError, match="error 4"):
        dev.write("vent", True)
    assert fake.sink_state["vent"] == 0


def test_stale_fragment_dropped_on_synchronous_resync(fake):
    """The synchronous-mode resync (a desynced _send) drops the fragment too (devices-F13)."""
    with LSC("/dev/ttyUSB0") as lsc:
        lsc.describe()
        lsc._rx_partial = b"=1.23,4."
        lsc._desynced = True
        fake.refuse = True
        with pytest.raises(LSCError, match="error 4"):
            lsc.command("vent", "ON")


def test_disconnect_releases_port_even_if_close_raises(fake, monkeypatch):
    """A corrupted port that errors on close() must STILL be released from the shared
    arbiter — else the device stays 'in use' and becomes undiscoverable until restart (#6)."""
    from ferrodac.core.serial_arbiter import PORTS_IN_USE
    dev = LSCDevice(ProbeResult(port="/dev/ttyUSB9", serial="0009", firmware="d",
                                product="P", schema=json.loads(json.dumps(SCHEMA))))
    dev._connect()
    lsc = dev._lsc
    assert "/dev/ttyUSB9" in PORTS_IN_USE                 # held while active
    monkeypatch.setattr(lsc, "close",                     # simulate a corrupted FTDI on close
                        lambda: (_ for _ in ()).throw(OSError("bad port")))
    try:
        dev._disconnect()
        assert "/dev/ttyUSB9" not in PORTS_IN_USE         # …released anyway
    finally:
        lsc.stop_reader()                                 # close was stubbed → stop the reader
        PORTS_IN_USE.discard("/dev/ttyUSB9")


def test_discover_releases_only_an_lsc_claim_on_a_vanished_port(fake, monkeypatch):
    """discover() drops an LSC's own claim on a port that is no longer present (the #6
    backstop), and nothing else: another driver's port (a TPG mid-USB-re-enumeration,
    an Edwards 'usb:' key) is that driver's to release (B6: dropping a TPG's entry let
    probes open its port under it, and its card kept the 'Access is denied'). The LSC
    device whose claim was dropped then frees nothing on its disconnect: a probe may
    hold that port by then."""
    from ferrodac.core.serial_arbiter import is_claimed, release, try_claim
    monkeypatch.setattr(LSCDevice, "_held", {})
    dev = LSCDevice(ProbeResult(port="/dev/ghost", serial="0007", firmware="d",
                                product="P", schema=json.loads(json.dumps(SCHEMA))))
    dev._connect()
    fake.devices.append(dev)
    assert LSCDevice._held == {"/dev/ghost": dev._port_claim} and is_claimed("/dev/ghost")
    others = ("COM_TPG", "usb:3-3")
    for key in others:
        assert try_claim(key)
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: [])   # all gone
    monkeypatch.setattr(mod, "probe_port", lambda p: None)
    try:
        LSCDevice.discover()
        assert not is_claimed("/dev/ghost") and LSCDevice._held == {}
        assert all(is_claimed(key) for key in others)
        assert try_claim("/dev/ghost")                    # the port is back, a probe holds it
        dev._disconnect()
        assert is_claimed("/dev/ghost")                   # not the LSC's to free any more
    finally:
        for key in others + ("/dev/ghost",):
            release(key)


def test_discover_reprobes_a_failed_port_after_cooldown(monkeypatch):
    """A transiently-failed probe is cached but re-probed after PROBE_RETRY_S, so a live
    device can't be stuck undiscoverable forever (issue #6)."""
    import ferrodac.devices.lsc as m
    from ferrodac.core.serial_arbiter import PORTS_IN_USE

    class _P:
        def __init__(self, d):
            self.device = d
    monkeypatch.setattr(m, "HAVE_SERIAL", True)
    monkeypatch.setattr(m.serial.tools.list_ports, "comports", lambda: [_P("/dev/probe0")])
    n = {"calls": 0}

    def _probe(_p):
        n["calls"] += 1
        return None                                       # always fails
    monkeypatch.setattr(m, "probe_port", _probe)
    m.LSCDevice._cache.pop("/dev/probe0", None)
    m.LSCDevice._probe_cooldown.pop("/dev/probe0", None)
    PORTS_IN_USE.discard("/dev/probe0")
    try:
        m.LSCDevice.discover()                            # probe #1 → fail → cached + cooldown
        assert n["calls"] == 1
        m.LSCDevice.discover()                            # within cooldown → NOT re-probed
        assert n["calls"] == 1
        m.LSCDevice._probe_cooldown["/dev/probe0"] = 0.0  # fast-forward past the cooldown
        m.LSCDevice.discover()                            # cooldown expired → re-probed
        assert n["calls"] == 2
    finally:
        m.LSCDevice._cache.pop("/dev/probe0", None)
        m.LSCDevice._probe_cooldown.pop("/dev/probe0", None)


def test_open_is_exclusive_on_posix_only(monkeypatch):
    """A live link opens with POSIX exclusive access so a stray reader can't corrupt it (#6);
    non-POSIX (Windows serial is exclusive by default) passes no such kwarg."""
    import ferrodac.devices.lsc as m
    captured = {}
    monkeypatch.setattr(m.serial, "Serial",
                        lambda port, baud, **kw: (captured.update(kw), FakeSerial())[1])
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m.sys, "platform", "linux")
    LSC("/dev/ttyUSB0").open()
    assert captured.get("exclusive") is True
    captured.clear()
    monkeypatch.setattr(m.sys, "platform", "win32")
    LSC("/dev/ttyUSB0").open()
    assert "exclusive" not in captured


def test_device_write_action_sends_do(fake):
    """A device-level ACTION write sends '<sink>:DO' (only TOGGLE was covered)."""
    dev = _device(fake)
    action = next(s for s in dev._sinks if s.id == "fib_xfer")
    fake.commands.clear()
    dev._write(action, None)
    assert "fib_xfer:DO" in fake.commands


# -- issue #12: operator prompts (?ASK/?DONE) → the request/response channel ---- #
#
# The firmware raises a modal on its front panel with `?ASK` and resolves it with
# `?DONE`; before this fix both fell through the =/#/! demux and were silently DROPPED.
# Now the driver classifies them into Ask/Done, surfaces ?ASK as a core.interaction
# Prompt via BaseDevice.ask, sends the answer back as `RESPOND <fw_id> <index>`, and
# drops a device-resolved (?DONE) prompt WITHOUT double-answering.

# -- controller: demux + parse (mirrors the =/#/! tests) --

def test_read_message_classifies_prompt_lines(fake):
    """read_message classifies '?' lines: ?ASK → Ask, ?DONE → Done (the demux fix)."""
    with LSC("/dev/ttyUSB0") as lsc:
        fake.inject("?ASK,2,confirm,critical,5000,2,Yes,No,Proceed, right now?")
        ask = lsc.read_message()
        assert isinstance(ask, Ask)
        assert (ask.id, ask.kind, ask.severity) == (2, "confirm", "critical")
        assert ask.timeout_ms == 5000 and ask.options == ("Yes", "No")
        assert ask.question == "Proceed, right now?"          # the tail keeps its comma
        fake.inject("?DONE,2,Yes,operator")
        done = lsc.read_message()
        assert isinstance(done, Done)
        assert (done.id, done.answer, done.by) == (2, "Yes", "operator")


def test_ask_before_reply_is_surfaced_synchronously(fake):
    """A '?ASK' interleaved before a '=' reply is surfaced via on_ask while the reply is
    still returned — the demux contract at the synchronous _await_reply site (manual §2)."""
    asks = []
    with LSC("/dev/ttyUSB0", on_ask=asks.append) as lsc:
        lsc.describe()
        fake.inject("?ASK,1,acknowledge,info,0,0,Refill the LN2 dewar")   # before the reply
        m = lsc.meas()
        assert m["p_loadlock"] == pytest.approx(8.4e-07)      # reply still parsed
    assert len(asks) == 1
    assert asks[0].kind == "acknowledge" and asks[0].question == "Refill the LN2 dewar"
    assert asks[0].options == ()                              # nopts 0 → no options


def test_malformed_ask_is_ignored_not_crashing(fake):
    """A short/garbled '?ASK' returns None (ignored like a bare line) — a bad prompt line
    never crashes the demux."""
    with LSC("/dev/ttyUSB0") as lsc:
        fake.inject("?ASK,bogus")                             # far too few fields
        assert lsc.read_message() is None
        fake.inject("?WAT,1,2,3")                             # unknown '?' verb
        assert lsc.read_message() is None


# -- device wrapper: ?ASK → Prompt via ask, RESPOND, ?DONE, PROMPTS? --

def _capture_prompts(dev):
    prompts = []
    dev.set_prompt_sink(lambda p, cb: prompts.append((p, cb)))
    return prompts


def test_done_withdraws_the_prompt_from_the_inbox(fake):
    """A '?DONE' (the front panel / another host answered) retires the prompt from the app
    inbox via BaseDevice.withdraw_prompt — a modal handled ON THE DEVICE stops lingering as
    pending. It's withdrawn by the SAME uuid the ?ASK raised it under."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = []
    dev.set_prompt_withdraw_sink(withdrawn.append)
    fake.inject("?ASK,9,confirm,warn,0,2,Yes,No,Retract the arm?")
    assert _spin(lambda: len(prompts) == 1)
    prompt, _cb = prompts[0]
    fake.inject("?DONE,9,Yes,panel")                    # answered on the instrument panel
    assert _spin(lambda: withdrawn == [prompt.id])      # withdrawn by the same Prompt uuid


def test_ask_raises_prompt_through_ask_path(fake):
    """A '?ASK' surfaced by the reader thread becomes a core.interaction Prompt delivered
    through BaseDevice.ask — the fields map correctly (mirrors the !EVT→tag path)."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,9,choice,warn,4500,2,FC,SEM,Which detector is installed?")
    assert _spin(lambda: len(prompts) == 1)
    prompt, _cb = prompts[0]
    assert prompt.kind == CHOICE
    assert list(prompt.options) == ["FC", "SEM"]
    assert prompt.question == "Which detector is installed?"
    assert prompt.severity == "warn"
    assert prompt.timeout == pytest.approx(4.5)              # ms → seconds
    assert prompt.device_id == dev.data_id                  # raised BY this device


def test_confirm_answer_writes_respond_index(fake):
    """Answering a confirm writes 'RESPOND <fw_id> <index>'. The firmware advertises a
    confirm as opt0=OptionFalse (negative), opt1=OptionTrue (affirmative), so the
    affirmative answer maps to index 1: True → 1, False → 0."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,7,confirm,warn,0,2,No,Yes,Retract the arm?")   # firmware order: opt0=No, opt1=Yes
    assert _spin(lambda: len(prompts) == 1)
    _p, on_response = prompts[0]
    on_response(True)                                        # operator answers Yes (the affirmative)
    # The RESPOND transaction now runs on a worker (on_response is GUI-safe) → spin for it.
    assert _spin(lambda: fake.responded == ["RESPOND 7 1"])  # affirmative → option index 1


def test_confirm_only_a_real_true_is_yes(fake):
    """G12: only the bool True is the firmware's yes. The store refuses a mistyped answer
    before the driver sees it; one that slipped through anyway ("yes", "No", 1 — all
    truthy) is RESPONDed as no (index 0), never as yes."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    for n, answer in enumerate(("yes", "No", 1), start=1):
        fake.inject(f"?ASK,{n},confirm,critical,0,2,No,Yes,Vent the chamber?")
        assert _spin(lambda n=n: len(prompts) == n)
        prompts[-1][1](answer)
        assert _spin(lambda n=n: len(fake.responded) == n)
    assert fake.responded == ["RESPOND 1 0", "RESPOND 2 0", "RESPOND 3 0"]


def test_choice_answer_maps_to_option_index(fake):
    """A choice answer (an option STRING) is mapped back to its firmware option INDEX."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,4,choice,info,0,3,idle,requested,accepted,Pick a state")
    assert _spin(lambda: len(prompts) == 1)
    _p, on_response = prompts[0]
    on_response("accepted")
    assert _spin(lambda: fake.responded == ["RESPOND 4 2"])  # "accepted" → index 2 (async now)


def test_done_drops_pending_without_double_answering(fake):
    """A '?DONE' (the panel or another host answered first) drops the pending prompt so a
    LATE operator answer is a guarded no-op — the device is NEVER double-answered."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,9,choice,info,0,2,FC,SEM,Which detector?")
    assert _spin(lambda: len(prompts) == 1)
    _p, on_response = prompts[0]
    fake.inject("?DONE,9,SEM,panel")                         # resolved on the front panel
    assert _spin(lambda: 9 not in dev._open_prompts)         # driver forgot the fw_id…
    on_response("SEM")                                       # …so a late answer does nothing
    with dev._prompt_lock:                                   # deterministic even though answers
        workers = list(dev._answer_threads)                  # are async now: a guarded no-op
    assert workers == []                                     # spawns NO RESPOND worker at all…
    assert fake.responded == []                              # …so NO RESPOND — no double-answer


def test_reannounced_ask_reuses_the_same_prompt(fake):
    """A re-announced fw_id (PROMPTS? / reconnect) re-uses the SAME Prompt object (uuid), so
    the idempotent-by-id store de-dups instead of showing the request twice."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,3,confirm,warn,0,2,Yes,No,Retract?")
    assert _spin(lambda: len(prompts) == 1)
    fake.inject("?ASK,3,confirm,warn,0,2,Yes,No,Retract?")   # PROMPTS?/reconnect re-emit
    assert _spin(lambda: len(prompts) == 2)                  # ask() fired again…
    assert prompts[1][0] is prompts[0][0]                    # …with the SAME Prompt (uuid)


# -- recycled firmware ids + the reconnect sweep (a fw_id is only a SLOT, not an identity) --

def _capture_withdrawals(dev):
    withdrawn = []
    dev.set_prompt_withdraw_sink(withdrawn.append)
    return withdrawn


def test_recycled_prompt_id_with_new_content_raises_new_prompt(fake):
    """The firmware recycles its small prompt ids: a ?ASK on an OPEN fw_id whose content
    (kind/options/question) differs is a NEW question, not a re-announce. It must raise a NEW
    Prompt (fresh uuid, the new options) and withdraw the stale one — never re-show the old
    question under the new slot."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = _capture_withdrawals(dev)
    fake.inject("?ASK,1,confirm,warn,0,2,No,Yes,Retract the arm?")
    assert _spin(lambda: len(prompts) == 1)
    fake.inject("?ASK,1,choice,info,0,3,Open gate,Vent,Abort,What now?")   # same id, new question
    assert _spin(lambda: len(prompts) == 2)
    old, new = prompts[0][0], prompts[1][0]
    assert old.kind == CONFIRM
    assert new.id != old.id                                  # a NEW request, not the stale one
    assert new.kind == CHOICE
    assert list(new.options) == ["Open gate", "Vent", "Abort"]
    assert new.question == "What now?"
    assert withdrawn == [old.id]                             # the stale prompt left the inbox
    #                                                          (withdrawn BEFORE the new ask)


def test_answer_to_superseded_prompt_is_dropped(fake):
    """An answer to the SUPERSEDED prompt (its on_response is still reachable from a stale
    surface) must not RESPOND: it would land on the recycled fw_id and answer the NEW question
    with the old answer's index ('Yes' → index 1 → 'Vent'). Only the current prompt answers."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,1,confirm,warn,0,2,No,Yes,Retract the arm?")
    assert _spin(lambda: len(prompts) == 1)
    fake.inject("?ASK,1,choice,info,0,3,Open gate,Vent,Abort,What now?")
    assert _spin(lambda: len(prompts) == 2)
    old_cb, new_cb = prompts[0][1], prompts[1][1]
    old_cb(True)                                             # a late 'Yes' to the OLD question
    with dev._prompt_lock:
        workers = list(dev._answer_threads)
    assert workers == []                                     # no RESPOND worker spawned…
    assert fake.responded == []                              # …so nothing reached the wire
    assert 1 in dev._open_prompts                            # the NEW prompt is still answerable
    new_cb("Vent")
    assert _spin(lambda: fake.responded == ["RESPOND 1 1"])  # "Vent" → index 1 of the new options


def test_reannounce_with_changed_timeout_reuses_prompt(fake):
    """A re-announce whose kind/options/question match is the SAME request even when the
    timeout (a countdown) or severity changed — it re-uses the same Prompt (no duplicate,
    no withdraw)."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = _capture_withdrawals(dev)
    fake.inject("?ASK,3,confirm,warn,5000,2,No,Yes,Retract?")
    assert _spin(lambda: len(prompts) == 1)
    fake.inject("?ASK,3,confirm,critical,2000,2,No,Yes,Retract?")
    assert _spin(lambda: len(prompts) == 2)
    assert prompts[1][0] is prompts[0][0]                    # same Prompt object (uuid)
    assert withdrawn == []


def test_reconnect_withdraws_prompts_not_reannounced(fake):
    """_open_prompts outlives a reconnect; a prompt the device dropped meanwhile (resolved on
    the panel while the link was down, so no ?DONE reached us) is NOT re-announced by
    PROMPTS?. Once the post-connect grace passes, the sweep withdraws it; a prompt that WAS
    re-announced is kept."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = _capture_withdrawals(dev)
    fake.inject("?ASK,3,confirm,warn,0,2,No,Yes,Retract?")
    assert _spin(lambda: len(prompts) == 1)
    stale = prompts[0][0]
    dev._disconnect()
    fake.reannounce = []                                     # the device no longer has id 3 open
    dev._connect()
    dev._sweep_unconfirmed_prompts(time.monotonic())         # inside the grace → not yet due
    assert withdrawn == []
    dev._sweep_unconfirmed_prompts(time.monotonic() + 5)     # grace over → swept
    assert withdrawn == [stale.id]
    assert 3 not in dev._open_prompts

    fake.inject("?ASK,4,confirm,warn,0,2,No,Yes,Vent?")
    assert _spin(lambda: len(prompts) == 2)
    dev._disconnect()
    fake.reannounce = ["?ASK,4,confirm,warn,0,2,No,Yes,Vent?"]   # still open → re-announced
    dev._connect()
    assert _spin(lambda: len(prompts) == 3)                  # the reader delivered the re-announce
    assert prompts[2][0] is prompts[1][0]
    dev._sweep_unconfirmed_prompts(time.monotonic() + 5)
    assert withdrawn == [stale.id]                           # the re-announced prompt is kept
    assert 4 in dev._open_prompts


def test_no_sweep_without_prompts_verb(fake):
    """Firmware without PROMPTS? can't re-announce, so a missing re-announce proves nothing:
    a reconnect on such firmware withdraws NOTHING (even though the first connect, where the
    verb worked, had scheduled a sweep)."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = _capture_withdrawals(dev)
    fake.inject("?ASK,3,confirm,warn,0,2,No,Yes,Retract?")
    assert _spin(lambda: len(prompts) == 1)
    dev._disconnect()
    fake.no_prompts = True
    dev._connect()
    dev._sweep_unconfirmed_prompts(time.monotonic() + 5)
    assert withdrawn == []
    assert 3 in dev._open_prompts


def test_poll_read_runs_the_due_reconnect_sweep(fake):
    """The sweep is driven from the poll path (_read), so no extra timer thread is needed."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    withdrawn = _capture_withdrawals(dev)
    fake.inject("?ASK,3,confirm,warn,0,2,No,Yes,Retract?")
    assert _spin(lambda: len(prompts) == 1)
    dev._disconnect()
    fake.reannounce = []
    dev._connect()
    dev._prompt_sweep_at = time.monotonic()                  # fast-forward the grace window
    _read(dev, "p_loadlock")
    assert withdrawn == [prompts[0][0].id]


def test_prompts_query_sent_on_connect(fake):
    """On connect the driver sends 'PROMPTS?' so a mid-modal reconnect re-announces any
    still-open front-panel prompt."""
    dev = _device(fake)
    assert "PROMPTS?" in fake.commands
    assert dev._lsc is not None


def test_connect_survives_firmware_without_prompts_verb(fake):
    """An '=ERR' to PROMPTS? (older firmware that lacks the verb) must NOT fail an
    otherwise-good connect — the driver tolerates it."""
    fake.no_prompts = True
    dev = _device(fake)                                      # _connect must still succeed
    assert dev._lsc is not None and dev._firmware == "demo-0.1"


def test_unknown_ask_kind_degrades_to_acknowledge(fake):
    """An unrecognised firmware kind degrades to ACKNOWLEDGE (a single OK) — a new kind
    still renders, never crashes."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,5,scan-select,info,0,0,New kind of question")
    assert _spin(lambda: len(prompts) == 1)
    assert prompts[0][0].kind == ACKNOWLEDGE
    prompts[0][1](True)                                      # OK → the single option, index 0
    assert _spin(lambda: fake.responded == ["RESPOND 5 0"])  # async RESPOND → spin for it


def test_on_response_returns_fast_even_with_io_lock_held(fake):
    """THE GUI-freeze fix: on_response runs on the GUI thread (interactions store), while
    the poll thread may hold the device io lock mid-MEAS for ~2 s. Answering must NOT
    block on that lock — it returns in well under 100 ms and the RESPOND transaction
    lands from a worker once the lock frees (DESIGN §21: callbacks are cheap)."""
    dev = _device(fake)
    prompts = _capture_prompts(dev)
    fake.inject("?ASK,7,confirm,warn,0,2,No,Yes,Retract the arm?")
    assert _spin(lambda: len(prompts) == 1)
    _p, on_response = prompts[0]

    held = threading.Event()
    release = threading.Event()

    def _mid_meas_poller():                                  # simulate the poll thread mid-MEAS
        with dev._io_lock:
            held.set()
            release.wait(5.0)

    poller = threading.Thread(target=_mid_meas_poller, daemon=True)
    poller.start()
    assert held.wait(2.0)                                    # the io lock is now HELD
    try:
        t0 = time.perf_counter()
        on_response(True)                                    # the operator clicks "Yes"
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.1                                 # returned immediately — no freeze
        assert fake.responded == []                          # …and could NOT have landed yet:
        #                                                      the lock is still held
    finally:
        release.set()
    poller.join(2.0)
    assert _spin(lambda: fake.responded == ["RESPOND 7 1"])  # the answer still reaches the wire


def _ports(monkeypatch, *names):
    rows = [type("P", (), {"device": n})() for n in names]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(rows))


@pytest.fixture
def lsc_state(monkeypatch):
    """The LSC driver's class-level discovery state, empty for the test."""
    monkeypatch.setattr(mod, "HAVE_SERIAL", True)
    for attr in ("_cache", "_probe_cooldown", "_held"):
        monkeypatch.setattr(LSCDevice, attr, {})


def test_discover_holds_a_port_only_while_probing_and_skips_one_claimed_mid_sweep(
        lsc_state, monkeypatch):
    """Each port is claimed for the length of its probe only; a port a device claims
    while the sweep is on another one is left alone (B1) and gets no failed-probe
    cooldown: it is probed on the next pass once it is free again."""
    from ferrodac.core.serial_arbiter import is_claimed, release, try_claim
    _ports(monkeypatch, "/dev/probe1", "/dev/probe2")
    seen: list = []
    late: list = []

    def probe(p):
        seen.append((p, is_claimed(p)))
        if not late:                                      # a device starts connecting
            late.append(({"/dev/probe1", "/dev/probe2"} - {p}).pop())
            assert try_claim(late[0])
        return None
    monkeypatch.setattr(mod, "probe_port", probe)
    try:
        LSCDevice.discover()
        assert seen == [(seen[0][0], True)] and not is_claimed(seen[0][0])
        assert late[0] not in LSCDevice._cache and late[0] not in LSCDevice._probe_cooldown
    finally:
        release(late[0])
    LSCDevice.discover()
    assert [p for p, _ in seen] == [seen[0][0], late[0]]


def test_an_lsc_is_found_for_sure(lsc_state, fake, monkeypatch):
    """Its *IDN? names maker and model: no other driver has anything to find there."""
    _ports(monkeypatch, "/dev/probe1")
    (dev,) = LSCDevice.discover()
    assert dev.describe().interface.params["port"] == "/dev/probe1"
    assert others_kept_away("/dev/probe1")


def test_the_cooldown_reprobe_skips_a_claimed_port(lsc_state, monkeypatch):
    """B2: the 30 s re-probe of a failed port must not open it while a device of any
    driver holds it (it collided with an Add, and wrote *IDN? at 1 Mbaud into it)."""
    from ferrodac.core.serial_arbiter import release, try_claim
    _ports(monkeypatch, "/dev/probe1")
    calls: list = []
    monkeypatch.setattr(mod, "probe_port", lambda p: calls.append(p))
    LSCDevice.discover()                                  # fails → cached + cooldown
    LSCDevice._probe_cooldown["/dev/probe1"] = 0.0        # the cooldown is over…
    assert try_claim("/dev/probe1")                       # …but a TPG connected there
    try:
        LSCDevice.discover()
        assert calls == ["/dev/probe1"]                   # not re-probed
    finally:
        release("/dev/probe1")
    LSCDevice.discover()
    assert calls == ["/dev/probe1", "/dev/probe1"]        # free again: re-probed


def test_a_busy_port_is_not_cached_and_is_found_on_the_next_pass(fake, lsc_state,
                                                                  monkeypatch):
    """An open refused with 'Access is denied' is no verdict: no cache entry, no
    failed-probe cooldown; the port is probed again on the next pass."""
    from winserial_fake import access_denied

    from ferrodac.core.serial_arbiter import is_claimed
    _ports(monkeypatch, "/dev/ttyUSB0")

    def refuse(port, *a, **k):
        raise access_denied(port)
    monkeypatch.setattr(mod.serial, "Serial", refuse)
    with pytest.raises(Exception, match="Access is denied"):
        probe_port("/dev/ttyUSB0")                        # a busy open raises, never None
    assert LSCDevice.discover() == []
    assert LSCDevice._cache == {} and LSCDevice._probe_cooldown == {}
    assert not is_claimed("/dev/ttyUSB0")
    monkeypatch.setattr(mod.serial, "Serial", lambda *a, **k: fake)
    assert [d.instance_id for d in LSCDevice.discover()] == ["lsc:0001"]
