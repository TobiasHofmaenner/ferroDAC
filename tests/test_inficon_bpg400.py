"""INFICON BPG400 driver against a simulated gauge.

``FakeGauge`` is the gauge end of the RS232C line as the manual (tina03e1-b §4.6)
describes it: a nine-byte frame every 20 ms from its current state, and the six
five-byte commands, each acknowledged by flipping the status toggle bit. ``FakeSerial``
serves its frames on the driver's fake monotonic clock (each frame costs 20 ms, a read
on a silent line costs the port timeout) and starts every flush mid-frame, so the
driver has to resynchronise on every read.
"""

import math
from types import SimpleNamespace

import pytest

from faults import fake_clock
from port_looks import others_kept_away

import ferrodac.devices.inficon_bpg400 as mod
from ferrodac.core.device import Status
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK
from ferrodac.devices.inficon_bpg400 import (
    BPG400Device,
    CommandError,
    Frame,
    GaugeInfo,
    NoFrame,
    command_frame,
    decode_frame,
    hardware_ident,
    listen,
    scan,
)

PORT = "/dev/ttyUSB0"


def raw_frame(status=0, error=0, measurement=0, version=20, sensor_type=10) -> bytes:
    data = bytes((5, status, error, measurement >> 8, measurement & 0xFF, version,
                  sensor_type))
    return bytes((7, *data, sum(data) & 0xFF))


def measurement_for(p_mbar: float, unit: int = 0) -> int:
    """The manual's rule run backwards: the count the gauge sends for p in its unit."""
    p_unit = p_mbar / (1.0, 1013.25 / 760.0, 0.01)[unit]
    return round(4000 * (math.log10(p_unit) + (12.5, 12.625, 10.5)[unit]))


class FakeGauge:
    """The gauge: its state, its frames, and how it takes commands."""

    def __init__(self, pressure=3.0e-7, emission=2, sensor_type=10, version=32):
        self.pressure = pressure          # mbar
        self.emission = emission          # 0 off, 1 25 µA, 2 5 mA, 3 degas
        self.unit = 0
        self.error = 0                    # the error byte
        self.adjusting = False
        self.toggle = False
        self.sensor_type = sensor_type
        self.version = version
        self.powered = True
        self.acks = True                  # flips the toggle bit on a correct command
        self.follows_degas = True
        self.stored_unit = None
        self.commands: list[bytes] = []   # every byte string written to the gauge

    def frame(self) -> bytes:
        status = (self.emission | (0x04 if self.adjusting else 0)
                  | (0x08 if self.toggle else 0) | self.unit << 4)
        return raw_frame(status, self.error, measurement_for(self.pressure, self.unit),
                         self.version, self.sensor_type)

    def receive(self, data: bytes) -> None:
        self.commands.append(bytes(data))
        if (not self.powered or len(data) != 5 or data[0] != 3
                or sum(data[1:4]) & 0xFF != data[4]):
            return
        cmd = tuple(data[1:4])
        if cmd[:2] == (16, 62) and cmd[2] in (0, 1, 2):
            self.unit = cmd[2]
        elif cmd == (32, 62, 62):
            self.stored_unit = self.unit
        elif cmd == (16, 93, 148) and self.follows_degas:
            self.emission = 3
        elif cmd == (16, 93, 105) and self.emission == 3:
            self.emission = 2
        if self.acks:
            self.toggle = not self.toggle


class FakeSerial:
    """A pyserial port with the gauge on the other end (or line noise, or nothing)."""

    def __init__(self, gauge, clock, noise=False, phase=4):
        self.gauge = gauge
        self.clock = clock
        self.noise = noise
        self.phase = phase                # bytes of a frame's tail pending after a flush
        self.pending = bytearray()
        self.is_open = True
        self.fail = None                  # an exception every read/write raises
        self.flushes = 0

    def _produce(self) -> None:
        if self.noise:
            self.pending += bytes(range(0x30, 0x39))
            self.clock.advance(0.02)
        elif self.gauge is not None and self.gauge.powered:
            self.pending += self.gauge.frame()
            self.clock.advance(0.02)

    @property
    def in_waiting(self) -> int:
        return len(self.pending)

    def reset_input_buffer(self) -> None:
        self.flushes += 1
        self.pending = bytearray()
        if self.phase and self.gauge is not None and self.gauge.powered and not self.noise:
            self.pending += self.gauge.frame()[-self.phase:]

    def read(self, size: int) -> bytes:
        if self.fail is not None:
            raise self.fail
        if len(self.pending) < size:
            before = len(self.pending)
            self._produce()
            if len(self.pending) == before:
                self.clock.advance(mod.PORT_TIMEOUT_S)     # a read on a silent line
        out, self.pending = bytes(self.pending[:size]), self.pending[size:]
        return out

    def write(self, data: bytes) -> int:
        if self.fail is not None:
            raise self.fail
        if self.gauge is not None:
            self.gauge.receive(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


@pytest.fixture
def env(monkeypatch):
    """One gauge on PORT behind a patched _open_serial and port list. Devices built with
    _device() are disconnected at teardown; the shared port registry must end clean."""
    clock = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clock.advance)
    gauge = FakeGauge()
    lines: dict = {PORT: {"gauge": gauge}}
    opened: list = []

    def open_serial(port):
        line = lines.get(port)
        if line is None or line.get("busy"):
            raise OSError(16, "Device or resource busy")
        opened.append(port)
        ser = FakeSerial(line.get("gauge"), clock, noise=line.get("noise", False))
        line["serial"] = ser
        return ser

    infos = [SimpleNamespace(device=PORT, serial_number="FT9XK2", location="1-1.2:1.0")]
    monkeypatch.setattr(mod, "_open_serial", open_serial)
    monkeypatch.setattr(mod, "discovery_ports", lambda: list(infos))
    monkeypatch.setattr(BPG400Device, "_cache", {})
    e = SimpleNamespace(gauge=gauge, lines=lines, opened=opened, infos=infos, clock=clock,
                        devices=[])
    yield e
    for dev in e.devices:
        dev.disconnect()
    with SERIAL_LOCK:
        assert not {p for p in PORTS_IN_USE if p in lines}, "a port was left claimed"


def _device(env, connect=True, port=PORT) -> BPG400Device:
    verdict = listen(port)
    assert verdict.kind == "gauge"
    dev = BPG400Device(verdict.info)
    env.devices.append(dev)
    if connect:
        dev.connect()
    return dev


def _read(dev, sid):
    """Read source ``sid`` (within one poll cycle every source shares the cycle's frame)."""
    return dev._read(next(s for s in dev._sources if s.id == sid))


def _next_cycle(env, dev):
    env.clock.advance(1.0 / dev._rate_hz)


# -- protocol -------------------------------------------------------------------------- #

def test_the_manual_example_frame_reads_1000_mbar():
    frame = decode_frame(bytes([7, 5, 0, 0, 242, 48, 20, 10, 69]))   # manual §4.6.1.1
    assert frame is not None
    assert frame.measurement == 62000
    assert frame.pressure_mbar() == pytest.approx(1000.0)
    assert (frame.emission, frame.unit, frame.error_code) == (0, "mbar", 0)
    assert (frame.firmware, frame.sensor_type) == ("1.0", 10)
    assert Frame(0, 0, 0, 32, 10).firmware == "1.6"                   # manual: 32 -> 1.6


def test_command_frames_are_the_manual_table():
    table = {"unit_mbar": [3, 16, 62, 0, 78], "unit_torr": [3, 16, 62, 1, 79],
             "unit_pa": [3, 16, 62, 2, 80], "store_unit": [3, 32, 62, 62, 156],
             "degas_on": [3, 16, 93, 148, 1], "degas_off": [3, 16, 93, 105, 214]}
    assert set(mod.COMMANDS) == set(table)
    for name, row in table.items():
        assert list(command_frame(name)) == row
    with pytest.raises(KeyError):
        command_frame("reset")                       # nothing outside the table is sendable


@pytest.mark.parametrize("unit,name,factor", [(0, "mbar", 1.0), (1, "Torr", 1013.25 / 760),
                                              (2, "Pa", 0.01)])
def test_pressure_is_reported_in_mbar_whatever_the_display_unit(unit, name, factor):
    frame = decode_frame(raw_frame(status=unit << 4, measurement=measurement_for(2.5e-6, unit)))
    assert frame.unit == name
    assert frame.pressure() * factor == pytest.approx(2.5e-6, rel=1e-3)
    assert frame.pressure_mbar() == pytest.approx(2.5e-6, rel=1e-3)


def test_undefined_unit_bits_give_no_pressure():
    frame = decode_frame(raw_frame(status=0x30, measurement=40000))
    assert frame.unit is None and math.isnan(frame.pressure_mbar())


def test_status_and_error_bits():
    for emission in range(4):
        assert decode_frame(raw_frame(status=emission)).emission == emission
    frame = decode_frame(raw_frame(status=0x04 | 0x08 | 0x10 | 0x02))
    assert (frame.adjusting, frame.toggle, frame.unit, frame.emission) == (True, True, "Torr", 2)
    for byte, code, sensor_error in ((0x50, 5, False), (0x80, 8, True), (0x90, 9, True),
                                     (0x0F, 0, False)):              # bits 0-3: not used
        frame = decode_frame(raw_frame(error=byte))
        assert (frame.error_code, frame.sensor_error) == (code, sensor_error)


def test_scan_resynchronises_and_rejects_a_bad_checksum():
    good = raw_frame(status=2, measurement=30000)
    bad = bytearray(raw_frame(status=1, measurement=30000))
    bad[5] ^= 0x01                                    # one bit off: checksum fails
    stream = b"\x07\x05\x00" + bytes(bad) + b"junk\x07" + good + good[:4]
    frames, used = scan(stream)
    assert [f.status for f in frames] == [2]
    assert stream[used:] == good[:4]                  # the head of the next frame is kept
    assert decode_frame(raw_frame()[:8]) is None


# -- discovery -------------------------------------------------------------------------- #

def test_listen_finds_the_gauge_without_sending_a_byte(env):
    verdict = listen(PORT)
    assert verdict.kind == "gauge"
    assert (verdict.info.sensor_type, verdict.info.firmware, verdict.info.unit) == (10, "1.6", "mbar")
    assert env.gauge.commands == []
    assert env.lines[PORT]["serial"].is_open is False     # the probe closes the port


def test_listen_tells_silence_from_other_traffic(env):
    env.gauge.powered = False
    assert listen(PORT).kind == "silent"
    env.lines["/dev/ttyUSB1"] = {"noise": True}
    assert listen("/dev/ttyUSB1").kind == "foreign"
    env.lines["/dev/ttyUSB2"] = {"gauge": FakeGauge(sensor_type=12)}
    assert listen("/dev/ttyUSB2").kind == "foreign"        # a gauge, but not a BPG400
    env.lines["/dev/ttyUSB3"] = {"busy": True}
    assert listen("/dev/ttyUSB3").kind == "unavailable"


def test_discover_identifies_caches_and_forgets(env):
    found = BPG400Device.discover()
    assert [d.instance_id for d in found] == [f"bpg400:{PORT}"]
    assert others_kept_away(PORT)
    desc = found[0].describe()
    assert desc.hardware_id == "BPG400:FT9XK2"
    assert (desc.manufacturer, desc.model, desc.firmware) == ("INFICON", "INFICON BPG400", "1.6")
    assert {s.id for s in desc.sinks} == {"degas", "display_unit", "store_unit"}
    assert len(env.opened) == 1

    assert len(BPG400Device.discover()) == 1                # cached: not listened to again
    assert len(env.opened) == 1

    env.infos.clear()                                       # the adapter is unplugged
    assert BPG400Device.discover() == []
    assert PORT not in BPG400Device._cache


def test_discover_skips_a_port_another_driver_holds(env):
    with SERIAL_LOCK:
        PORTS_IN_USE.add(PORT)
    try:
        assert BPG400Device.discover() == []
        assert env.opened == []
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard(PORT)


def test_a_silent_port_is_listened_to_again_but_other_traffic_is_not(env):
    env.gauge.powered = False
    env.lines["/dev/ttyUSB1"] = {"noise": True}
    env.infos.append(SimpleNamespace(device="/dev/ttyUSB1", serial_number="", location=None))
    assert BPG400Device.discover() == []
    assert sorted(env.opened) == [PORT, "/dev/ttyUSB1"]

    env.gauge.powered = True                                # the gauge gets its 24 V
    env.clock.advance(mod.PROBE_RETRY_S - 1)
    assert BPG400Device.discover() == []                    # not yet due
    env.clock.advance(2)
    assert [d.instance_id for d in BPG400Device.discover()] == [f"bpg400:{PORT}"]
    assert env.opened.count("/dev/ttyUSB1") == 1            # the other instrument: left alone


def test_hardware_ident():
    info = GaugeInfo(PORT, 10, "1.0", "mbar")
    assert hardware_ident(info) == PORT                     # an adapter without a serial
    info.usb_serial = "FT4X"
    assert hardware_ident(info) == "FT4X"
    info.usb_interface = "2"                                # port C of a quad adapter
    assert hardware_ident(info) == "FT4X:if2"


# -- connect and read -------------------------------------------------------------------- #

def test_connect_claims_the_port_and_disconnect_releases_it(env):
    dev = _device(env, connect=False)
    env.gauge.unit = 1                                          # changed on the gauge itself
    dev.connect()
    assert dev.status == Status.CONNECTED
    assert PORT in PORTS_IN_USE
    assert dev._sink_values["display_unit"] == "Torr"         # controls show the real state
    assert dev._sink_values["degas"] is False
    dev.disconnect()
    assert PORT not in PORTS_IN_USE
    assert env.gauge.commands == []


def test_connect_to_a_silent_gauge_fails_and_frees_the_port(env):
    dev = _device(env, connect=False)
    env.gauge.powered = False
    with pytest.raises(NoFrame, match="gauge powered"):
        dev.connect()
    assert dev.status == Status.ERROR
    assert PORT not in PORTS_IN_USE


def test_connect_to_a_port_that_will_not_open_frees_the_port(env):
    dev = _device(env, connect=False)
    env.lines[PORT]["busy"] = True                              # another program holds it
    with pytest.raises(OSError):
        dev.connect()
    assert PORT not in PORTS_IN_USE
    env.lines[PORT]["busy"] = False
    dev.connect()                                               # and it can still connect
    assert dev.status == Status.CONNECTED


def test_sources_follow_the_gauge(env):
    env.gauge.pressure, env.gauge.emission, env.gauge.unit = 4.2e-8, 2, 2
    dev = _device(env)
    assert _read(dev, "pressure")[0] == pytest.approx(4.2e-8, rel=1e-3)
    assert _read(dev, "emission") == (2.0, 0)
    assert _read(dev, "hot_cathode") == (1.0, 0)
    assert _read(dev, "degas") == (0.0, 0)
    assert _read(dev, "adjusting") == (0.0, 0)
    assert _read(dev, "sensor_error") == (0.0, 0)
    assert _read(dev, "error_code") == (0.0, 0)

    env.gauge.pressure, env.gauge.emission = 950.0, 0           # vented: Pirani only
    _next_cycle(env, dev)
    assert _read(dev, "pressure")[0] == pytest.approx(950.0, rel=1e-3)
    assert _read(dev, "hot_cathode") == (0.0, 0)
    assert env.gauge.commands == []                             # reading never transmits


def test_one_frame_feeds_every_source_of_a_poll_cycle(env):
    dev = _device(env)
    ser = env.lines[PORT]["serial"]
    before = ser.flushes
    for src in dev._sources:
        dev._read(src)
    assert ser.flushes == before + 1
    _next_cycle(env, dev)
    dev._read(dev._sources[0])
    assert ser.flushes == before + 2


@pytest.mark.parametrize("byte,code", [(0x80, 8), (0x90, 9)])
def test_a_sensor_error_makes_the_pressure_invalid(env, byte, code):
    env.gauge.error = byte
    dev = _device(env)
    value, status = _read(dev, "pressure")
    assert math.isnan(value) and status == 2
    assert _read(dev, "sensor_error") == (1.0, 0)
    assert _read(dev, "error_code") == (float(code), 0)


def test_a_poorly_adjusted_pirani_is_a_warning_not_an_invalid_pressure(env):
    env.gauge.error = 0x50
    dev = _device(env)
    assert _read(dev, "pressure")[1] == 0
    assert _read(dev, "pirani_warning") == (1.0, 0)
    assert _read(dev, "sensor_error") == (0.0, 0)


def test_silence_reads_nan_keeps_the_port_and_tags_once(env):
    dev = _device(env)
    tags = []
    dev.set_tag_sink(tags.append)
    _read(dev, "pressure")
    env.gauge.powered = False
    for _ in range(3):
        _next_cycle(env, dev)
        value, status = _read(dev, "pressure")
        assert math.isnan(value) and status == 1
    assert dev._link_healthy() is True                          # the port stays open
    assert "no data from the gauge" in dev._last_error
    assert [t.label for t in tags] == ["BPG400 stopped sending data"]
    assert tags[0].severity == "warn"

    env.gauge.powered = True
    _next_cycle(env, dev)
    assert _read(dev, "pressure")[1] == 0
    assert dev._last_error is None
    assert tags[-1].label == "BPG400 sending data again"


def test_a_serial_error_drops_the_link_and_a_reconnect_restores_it(env):
    dev = _device(env)
    env.lines[PORT]["serial"].fail = OSError(5, "Input/output error")
    _next_cycle(env, dev)
    assert _read(dev, "pressure")[1] == 1
    assert dev._link_healthy() is False                         # the supervisor takes over
    assert "Input/output error" in dev._last_error
    assert PORT in PORTS_IN_USE                                 # still ours while it recovers
    dev.reconnect_backoff = 0.0                                 # BaseDevice._throttle: real clock
    dev._supervise()                                            # link down: ERROR, port freed
    assert dev.status == Status.ERROR and PORT not in PORTS_IN_USE
    dev._supervise()                                            # the port is there: reconnect
    assert dev.status == Status.CONNECTED and dev._link_healthy() is True
    _next_cycle(env, dev)
    assert _read(dev, "pressure")[1] == 0


def test_check_on_an_active_device_with_a_dropped_link_reconnects_it(env):
    dev = _device(env)
    dev._drop_link("test")
    assert dev.check().ok                                       # no wait on its own claim
    assert dev._link_healthy() is True and PORT in PORTS_IN_USE


# -- control ------------------------------------------------------------------------------ #

def test_display_unit_write_sends_the_command_and_waits_for_the_unit(env):
    dev = _device(env)
    dev.write("display_unit", "Pa")
    assert env.gauge.commands == [command_frame("unit_pa")]
    assert env.gauge.unit == 2
    assert dev._sink_values["display_unit"] == "Pa"
    _next_cycle(env, dev)
    assert _read(dev, "pressure")[0] == pytest.approx(3.0e-7, rel=1e-3)   # still mbar

    dev.write("display_unit", "Pa")                             # already: nothing sent
    assert len(env.gauge.commands) == 1


def test_store_unit_sends_its_command(env):
    dev = _device(env)
    dev.write("display_unit", "Torr")
    dev.write("store_unit")
    assert env.gauge.commands[-1] == command_frame("store_unit")
    assert env.gauge.stored_unit == 1


def test_degas_runs_only_at_5_mA_below_7p2e_6_mbar(env):
    env.gauge.pressure, env.gauge.emission = 2.0e-5, 1          # 25 µA range
    dev = _device(env)
    with pytest.raises(ValueError, match="degas refused"):
        dev.write("degas", True)
    env.gauge.pressure, env.gauge.emission = 9.0e-6, 2          # 5 mA but above the limit
    _next_cycle(env, dev)
    with pytest.raises(ValueError, match="degas refused"):
        dev.write("degas", True)
    assert env.gauge.commands == []
    assert dev._sink_values["degas"] is False


def test_degas_on_and_off(env):
    dev = _device(env)                                          # 3e-7 mbar at 5 mA
    tags = []
    dev.set_tag_sink(tags.append)
    _read(dev, "degas")
    dev.write("degas", True)
    assert env.gauge.commands == [command_frame("degas_on")]
    assert dev._sink_values["degas"] is True
    assert _read(dev, "degas") == (1.0, 0)
    dev.write("degas", False)
    assert env.gauge.commands[-1] == command_frame("degas_off")
    assert dev._sink_values["degas"] is False
    assert [t.label for t in tags] == ["BPG400 degas started", "BPG400 degas ended"]


def test_degas_that_ends_by_itself_shows_on_the_control(env):
    dev = _device(env)
    dev.write("degas", True)
    dev.take_sink_dirty()
    env.gauge.emission = 2                                      # the gauge's 3 min are up
    _next_cycle(env, dev)
    _read(dev, "degas")
    assert dev._sink_values["degas"] is False
    assert dev.take_sink_dirty() is True


def test_an_unacknowledged_command_is_resent_once_then_raises(env):
    dev = _device(env)
    env.gauge.acks = False
    with pytest.raises(CommandError, match="did not acknowledge"):
        dev.write("display_unit", "Torr")
    assert env.gauge.commands == [command_frame("unit_torr")] * 2
    assert dev._sink_values["display_unit"] == "mbar"           # never shown as accepted
    _next_cycle(env, dev)
    _read(dev, "pressure")                                      # ...until the gauge shows it
    assert dev._sink_values["display_unit"] == "Torr"


def test_degas_acknowledged_but_not_started_raises(env):
    dev = _device(env)
    env.gauge.follows_degas = False
    with pytest.raises(CommandError, match="did not follow"):
        dev.write("degas", True)
    assert dev._sink_values["degas"] is False


def test_a_write_while_the_link_is_down_raises(env):
    dev = _device(env)
    dev._drop_link("test")
    with pytest.raises(RuntimeError, match="link is down"):
        dev.write("degas", False)


def test_a_write_to_a_silent_gauge_raises(env):
    dev = _device(env)
    env.gauge.powered = False
    with pytest.raises(NoFrame):
        dev.write("display_unit", "Torr")
    assert env.gauge.commands == []


# -- tags --------------------------------------------------------------------------------- #

def test_sensor_errors_tag_as_they_appear_and_clear(env):
    env.gauge.error = 0x80                                      # present at connect: baseline
    dev = _device(env)
    tags = []
    dev.set_tag_sink(tags.append)
    _read(dev, "pressure")
    assert tags == []
    env.gauge.error = 0x00
    _next_cycle(env, dev)
    _read(dev, "pressure")
    env.gauge.error = 0x90
    _next_cycle(env, dev)
    _read(dev, "pressure")
    env.gauge.error = 0x50
    _next_cycle(env, dev)
    _read(dev, "pressure")
    assert [(t.label, t.severity, t.kind) for t in tags] == [
        ("BPG400 error cleared", "info", "alarm"),
        ("BPG400: Pirani error", "critical", "alarm"),
        ("BPG400: Pirani adjusted poorly", "warn", "warning"),
    ]
    assert all(t.origin_id == dev.data_id and t.immutable for t in tags)


# -- check -------------------------------------------------------------------------------- #

def test_check_reports_the_live_gauge_or_connects_once(env):
    dev = _device(env, connect=False)
    result = dev.check()
    assert result.ok and "sends data" in result.summary
    assert PORT not in PORTS_IN_USE                             # let go again
    dev.connect()
    _read(dev, "pressure")
    result = dev.check()
    assert result.ok and "3.00e-07 mbar" in result.summary and "5 mA" in result.summary
    env.gauge.powered = False
    dev.disconnect()
    assert not dev.check().ok
