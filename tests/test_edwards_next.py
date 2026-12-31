"""Edwards nEXT turbo driver (``devices/edwards_next.py``) against an in-memory pump.

The pump is ``FakePump``: a nEXT controller's Modbus slave (function 0x04 over input
registers) seeded with raw values read from a real nEXT85iD at full speed. It sits
behind either transport: ``FakeSerial`` (the pyserial surface) or ``FakeUsbDevice``
(the pyusb surface of the FTDI bridge, which prefixes every bulk-IN packet with two
modem-status bytes and answers status-only packets while idle). The framing tests use
frames captured from that pump. The driver's sleeps advance a fake clock instantly.

Covered: framing and parsing, retries and resync, identity and scaling, both
transports, discovery (vendor-id candidates only, the slave scan, the tty/raw-USB
dedupe, verdict cache and back-off, the arbiter, access errors), the read path,
link drop and the supervisor's reconnect, the same-pump check on reconnect, tags, and
that nothing but read requests is ever sent.
"""

import logging
import math
from types import SimpleNamespace

import pytest
import usb.core
import usb.util

from faults import fake_clock
from port_looks import others_kept_away

import ferrodac.devices.edwards_next as mod
from ferrodac.core.device import Status
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK
from ferrodac.devices.edwards_next import (
    EdwardsNextDevice,
    ModbusError,
    NextLink,
    NextPump,
    PumpIdentity,
    ProtocolError,
    crc16,
    read_input_request,
    run_state,
    words_to_text,
)

SERIAL_NO = "260861408"


# =================================================================================== #
#  The fake pump
# =================================================================================== #
def _crc(data: bytes) -> int:                       # written independently of the driver's
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            lsb = crc & 1
            crc >>= 1
            if lsb:
                crc ^= 0xA001
    return crc


def _frame(slave: int, fc: int, payload: bytes) -> bytes:
    body = bytes((slave, fc)) + payload
    c = _crc(body)
    return body + bytes((c & 0xFF, c >> 8))


def _text(text: str, n: int) -> list:
    raw = text.encode("ascii").ljust(2 * n, b" ")[:2 * n]
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 2 * n, 2)]


def full_speed_registers() -> dict:
    """Input registers of the nEXT85iD read at full speed (raw words)."""
    regs: dict = {}

    def put(start, words):
        for i, w in enumerate(words):
            regs[start + i] = w

    put(0x0010, _text("NEXT85ID CF63 NW16/NW16 80W", 15))
    put(0x0030, _text("D39659611 A", 8))
    put(0x0040, [1800, 100, 50, 200, 20])                   # F, V, I, T, analogue FSVs
    put(0x0060, [0x00BA, 0x0500, 0x0000, 0x0000, 0x0000])   # status01/02, warn, latched, fault
    put(0x0070, [0x6AAB, 0x6AA8, 0x0007, 0xC433, 0x0104, 0x1E1C, 0x0036, 0x1C8C,
                 0x2497, 0x1B6C, 0x4FA6, 0x6AA8, 0x0142, 0x1124, 0x004C, 0x8000])
    put(0x00E0, [0x6AAB])                                   # run speed: 1500 Hz
    put(0x0400, _text("nEXT-P1       [TIC PUMP CLASS]", 15))
    put(0x0410, _text("B8G211C01", 8))
    put(0x0418, _text(SERIAL_NO, 7))
    put(0x0701, [0x1FF0, 0x2083])                           # pump body, impeller
    put(0x18D0, _text("Build: 1.1.04", 15))
    put(0x1928, _text("260753415", 7))
    put(0x1CC0, [0x000D, 0xD4D4, 47, 19953])                # 906452 s, cycles, remaining
    return regs


class FakePump:
    """A nEXT controller's Modbus slave: input registers, function 0x04 only.

    Hooks: ``powered`` (False = silence), ``drop_next(n)``, ``corrupt_next()``,
    ``exception_next(code)``, ``set_text(reg, text, n)``. ``requests`` logs every
    host frame."""

    def __init__(self, registers=None, slave: int = 1):
        self.regs = dict(registers if registers is not None else full_speed_registers())
        self.slave = slave
        self.powered = True
        self.requests: list = []
        self._drop = 0
        self._corrupt = 0
        self._exception = None

    def drop_next(self, n: int = 1) -> None:
        self._drop += n

    def corrupt_next(self) -> None:
        self._corrupt += 1

    def exception_next(self, code: int) -> None:
        self._exception = code

    def set_text(self, reg: int, text: str, n: int) -> None:
        for i, w in enumerate(_text(text, n)):
            self.regs[reg + i] = w

    def answer(self, req: bytes):
        self.requests.append(req)
        if not self.powered:
            return None
        if self._drop:
            self._drop -= 1
            return None
        if len(req) != 8 or _crc(req[:-2]) != int.from_bytes(req[-2:], "little"):
            return None
        addr, fc = req[0], req[1]
        if addr != self.slave:
            return None
        if self._exception is not None:
            code, self._exception = self._exception, None
            return _frame(addr, fc | 0x80, bytes((code,)))
        if fc != 0x04:
            return _frame(addr, fc | 0x80, b"\x01")
        start = int.from_bytes(req[2:4], "big")
        count = int.from_bytes(req[4:6], "big")
        if not count or any(r not in self.regs for r in range(start, start + count)):
            return _frame(addr, fc | 0x80, b"\x02")
        reply = _frame(addr, fc, bytes((2 * count,)) + b"".join(
            (self.regs[r] & 0xFFFF).to_bytes(2, "big") for r in range(start, start + count)))
        if self._corrupt:
            self._corrupt -= 1
            reply = reply[:-1] + bytes((reply[-1] ^ 0xFF,))
        return reply


class FakeSerial:
    """The pyserial surface the driver touches, with ``pump`` at the far end."""

    def __init__(self, pump: FakePump):
        self.pump = pump
        self.is_open = True
        self.timeout = 0.4
        self.resets = 0
        self.fail: Exception | None = None
        self._rx = bytearray()

    def write(self, data) -> int:
        if not self.is_open:
            raise OSError("write to a closed port")
        if self.fail is not None:
            raise self.fail
        reply = self.pump.answer(bytes(data))
        if reply:
            self._rx += reply
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, n: int = 1) -> bytes:
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def reset_input_buffer(self) -> None:
        self.resets += 1
        self._rx.clear()

    def close(self) -> None:
        self.is_open = False


class _InEndpoint:
    bEndpointAddress = 0x81
    bmAttributes = usb.util.ENDPOINT_TYPE_BULK

    def __init__(self, dev):
        self.dev = dev
        self.wMaxPacketSize = dev.packet

    def read(self, size, timeout=None):
        dev = self.dev
        dev.clock.advance(0.016)                     # the bridge's latency timer
        if dev.unplugged:
            raise usb.core.USBError("No such device", errno=19)
        chunk = bytes(dev.rx[:dev.packet - 2])
        del dev.rx[:dev.packet - 2]
        return bytearray(b"\x11\x60" + chunk)       # modem + line status, then data


class _OutEndpoint:
    bEndpointAddress = 0x02
    bmAttributes = usb.util.ENDPOINT_TYPE_BULK
    wMaxPacketSize = 64

    def __init__(self, dev):
        self.dev = dev

    def write(self, data, timeout=None):
        if self.dev.unplugged:
            raise usb.core.USBError("No such device", errno=19)
        reply = self.dev.pump.answer(bytes(data))
        if reply:
            self.dev.rx += reply
        return len(data)


class FakeUsbDevice:
    """The pyusb surface of the pump's FTDI bridge."""

    idVendor = 0x25CD

    def __init__(self, pump, clock, bus=3, ports=(3,), packet=64, pid=0x0010):
        self.pump, self.clock = pump, clock
        self.bus, self.port_numbers, self.address, self.idProduct = bus, ports, 7, pid
        self.packet = packet
        self.rx = bytearray()
        self.ctrl: list = []
        self.claimed = False
        self.claim_error = None
        self.unplugged = False
        self._intf = [_InEndpoint(self), _OutEndpoint(self)]

    def get_active_configuration(self):
        return {(0, 0): self._intf}

    def set_configuration(self):
        pass

    def ctrl_transfer(self, bm, req, value, index, data, timeout=None):
        self.ctrl.append((req, value))
        if req == 0 and value == 1:                   # purge RX
            self.rx.clear()

    def is_kernel_driver_active(self, interface):
        return False


# =================================================================================== #
#  Fixtures
# =================================================================================== #
@pytest.fixture
def env(monkeypatch):
    """A clean driver: fake clock, patched serial opening, port enumeration and USB.

    ``env.ports``: port name -> FakePump behind a serial port; ``env.port_list``: what
    pyserial enumerates; ``env.usb``: fake USB devices; ``env.bound``: USB paths an OS
    driver owns. Devices in ``env.devices`` are disconnected at teardown and the
    arbiter is checked clean."""
    clk = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clk.advance)
    e = SimpleNamespace(clock=clk, ports={}, opens=[], open_errors={}, serials={},
                        port_list=[], usb=[], bound=set(), claims=[], devices=[])

    def open_serial(port, timeout=mod.READ_TIMEOUT_S):
        e.opens.append(port)
        if port in e.open_errors:
            raise e.open_errors[port]
        if port not in e.ports:
            raise OSError(f"could not open port {port!r}")
        ser = FakeSerial(e.ports[port])
        e.serials[port] = ser
        return ser

    def claim(dev, interface):
        if dev.claim_error is not None:
            raise dev.claim_error
        dev.claimed = True
        e.claims.append(mod.usb_path(dev))

    monkeypatch.setattr(mod, "_open_serial", open_serial)
    monkeypatch.setattr(mod, "discovery_ports", lambda: list(e.port_list))
    monkeypatch.setattr(mod, "_driver_bound", lambda dev, path: path in e.bound)
    monkeypatch.setattr(mod, "usb_core", SimpleNamespace(
        find=lambda find_all=False, idVendor=None: [d for d in e.usb if not d.unplugged],
        USBError=usb.core.USBError, USBTimeoutError=usb.core.USBTimeoutError))
    monkeypatch.setattr(mod, "usb_util", SimpleNamespace(
        claim_interface=claim,
        release_interface=lambda dev, i: setattr(dev, "claimed", False),
        dispose_resources=lambda dev: None,
        find_descriptor=usb.util.find_descriptor,
        endpoint_direction=usb.util.endpoint_direction,
        endpoint_type=usb.util.endpoint_type,
        ENDPOINT_IN=usb.util.ENDPOINT_IN, ENDPOINT_OUT=usb.util.ENDPOINT_OUT,
        ENDPOINT_TYPE_BULK=usb.util.ENDPOINT_TYPE_BULK))
    monkeypatch.setattr(mod, "HAVE_USB", True)
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(EdwardsNextDevice, "_cache", {})
    monkeypatch.setattr(EdwardsNextDevice, "_warned", set())
    yield e
    for dev in e.devices:
        dev.disconnect()
    with SERIAL_LOCK:
        leaked = {k for k in PORTS_IN_USE if k.startswith(("usb:", "COM", "/dev/tty"))}
        PORTS_IN_USE.difference_update(leaked)
    assert not leaked, f"arbiter left holding {leaked}"


def edwards_port(name="COM5", location="", vid=0x25CD, pid=0x0010, hwid=None):
    return SimpleNamespace(device=name, vid=vid, pid=pid, serial_number=None,
                           location=location, hwid=hwid or f"USB VID:PID={vid:04X}:{pid:04X}")


def serial_pump(env, name="COM5", pump=None, **port):
    pump = pump or FakePump()
    env.ports[name] = pump
    env.port_list.append(edwards_port(name, **port))
    return pump


def usb_pump(env, pump=None, **kw):
    pump = pump or FakePump()
    dev = FakeUsbDevice(pump, env.clock, **kw)
    env.usb.append(dev)
    return pump, dev


def discover(env):
    found = EdwardsNextDevice.discover()
    env.devices.extend(found)
    return found


def connected(env, dev):
    dev.connect()
    return dev


def all_reads(dev) -> dict:
    return {s.id: dev._read(s) for s in dev._sources}


def assert_read_only(pump: FakePump) -> None:
    assert pump.requests, "the pump saw no traffic"
    assert {r[1] for r in pump.requests} == {0x04}, "a non-read frame was sent"


class ScriptedTransport:
    """A transport replaying canned reply bytes (for frames captured from the pump)."""

    def __init__(self, *replies: bytes):
        self.replies = list(replies)
        self.sent: list = []
        self._rx = bytearray()
        self.discards = 0

    def write(self, data):
        self.sent.append(bytes(data))
        if self.replies:
            self._rx += self.replies.pop(0)

    def read(self, n, timeout):
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def discard_input(self):
        self.discards += 1
        self._rx.clear()

    def close(self):
        pass


# =================================================================================== #
#  Framing and the link (frames captured from a nEXT85iD over USB)
# =================================================================================== #
def test_read_input_request_matches_a_frame_the_pump_answered():
    assert read_input_request(1, 0x0400, 4) == bytes.fromhex("010404000004f0f9")
    assert read_input_request(1, 0x1920, 4) == bytes.fromhex("010419200004f75f")
    assert crc16(bytes.fromhex("010404000004")) == 0xF9F0


def test_link_parses_a_captured_reply():
    t = ScriptedTransport(bytes.fromhex("010408 6e45 5854 2d50 3120 968c".replace(" ", "")))
    words = NextLink(t).read_input(0x0400, 4)
    assert words == [0x6E45, 0x5854, 0x2D50, 0x3120]
    assert words_to_text(words) == "nEXT-P1"
    assert t.discards == 1                        # input discarded before the request


def test_link_raises_a_modbus_exception_at_once():
    exc = _frame(1, 0x84, b"\x02")
    t = ScriptedTransport(exc, exc, exc)
    with pytest.raises(ModbusError) as info:
        NextLink(t).read(0x0420, 1)
    assert info.value.code == 2 and len(t.sent) == 1          # no retry of an answer


@pytest.mark.parametrize("reply", [
    b"",                                                       # silence
    bytes.fromhex("010408") + b"\x00" * 4,                     # truncated
    bytes.fromhex("020408") + b"\x00" * 10,                    # another slave
    bytes.fromhex("010308") + b"\x00" * 10,                    # another function
])
def test_link_rejects_what_is_not_an_answer_and_retries(env, reply):
    good = bytes.fromhex("0104086e4558542d50312096 8c".replace(" ", ""))
    t = ScriptedTransport(reply, good)
    assert words_to_text(NextLink(t).read(0x0400, 4)) == "nEXT-P1"
    assert len(t.sent) == 2


def test_link_rejects_a_bad_crc(env):
    pump = FakePump()
    pump.corrupt_next()
    ser = FakeSerial(pump)
    link = NextLink(mod.SerialTransport(ser))
    with pytest.raises(ProtocolError, match="bad CRC"):
        link.read_input(0x0400, 4)
    assert words_to_text(link.read(0x0400, 4)) == "nEXT-P1"     # the next exchange is clean


def test_link_gives_up_after_three_silent_tries(env):
    pump = FakePump()
    pump.powered = False
    with pytest.raises(ProtocolError, match="after 3 tries"):
        NextLink(mod.SerialTransport(FakeSerial(pump))).read(0x0400, 4)
    assert len(pump.requests) == 3


# =================================================================================== #
#  The controller: identity, scaling, state
# =================================================================================== #
def test_identify_reads_the_pump_and_drive():
    ident = NextPump(NextLink(mod.SerialTransport(FakeSerial(FakePump())))).identify()
    assert ident == PumpIdentity(
        pump_type="nEXT-P1",
        application="NEXT85ID CF63 NW16/NW16 80W", part_number="B8G211C01",
        serial=SERIAL_NO, drive_serial="260753415", software="D39659611 A, Build: 1.1.04")
    assert ident.hardware_id == SERIAL_NO
    assert ident.short_model == "nEXT85ID"


@pytest.mark.parametrize("serial, drive, expected", [
    ("260861408", "x", "260861408"),
    ("Not Known", "260753415", "drive-260753415"),
    ("", "", ""),
])
def test_hardware_id_prefers_the_pump_serial(serial, drive, expected):
    assert PumpIdentity("nEXT-P1", serial=serial, drive_serial=drive).hardware_id == expected


def test_snapshot_scales_like_the_real_pump():
    pump = NextPump(NextLink(mod.SerialTransport(FakeSerial(FakePump()))))
    pump.load_scaling()
    snap = pump.snapshot()
    assert pump.fsv["P"] == 5000.0 and pump.run_speed == pytest.approx(1500.0, abs=0.1)
    assert snap["rotor_speed"] == pytest.approx(1499.9, abs=0.05)
    assert snap["speed_percent"] == pytest.approx(99.99, abs=0.01)
    assert snap["supply_voltage"] == pytest.approx(23.52, abs=0.01)
    assert snap["supply_current"] == pytest.approx(0.491, abs=0.001)
    assert snap["supply_power"] == pytest.approx(11.60, abs=0.01)
    # V x I == P: the inferred power full scale holds
    assert snap["supply_voltage"] * snap["supply_current"] == pytest.approx(snap["supply_power"], rel=0.01)
    assert snap["motor_power"] == pytest.approx(8.24, abs=0.01)
    assert snap["motor_temperature"] == pytest.approx(44.6, abs=0.05)
    assert snap["controller_temperature"] == pytest.approx(42.8, abs=0.05)
    assert snap["heatsink_temperature"] == pytest.approx(57.2, abs=0.05)
    assert pump.counters() == {"run_hours": pytest.approx(251.79, abs=0.01), "start_stop_cycles": 47.0}


def test_temperatures_are_signed():
    fake = FakePump()
    fake.regs[0x0701] = 0xF000                       # pump body reads below zero
    pump = NextPump(NextLink(mod.SerialTransport(FakeSerial(fake))))
    pump.load_scaling()
    assert pump.snapshot()["pump_temperature"] == pytest.approx(-25.0)


def test_implausible_full_scale_values_are_refused():
    fake = FakePump()
    fake.regs[0x0040] = 0
    pump = NextPump(NextLink(mod.SerialTransport(FakeSerial(fake))))
    with pytest.raises(ProtocolError, match="full-scale"):
        pump.load_scaling()


@pytest.mark.parametrize("status01, speed, setpoint, state", [
    (0x00BA, 1500, 1500, "at speed"),       # the real full-speed word also has 'accelerating'
    (0x0001, 21.5, 0, "decelerating"),
    (0x0012, 700, 1500, "accelerating"),
    (0x0014, 1050, 1050, "standby"),
    (0x0000, 0, 0, "stopped"),
    (0x0000, 0, 1500, "running"),
])
def test_run_state(status01, speed, setpoint, state):
    assert run_state({"status01": status01, "rotor_speed": speed,
                      "speed_setpoint": setpoint}) == state


# =================================================================================== #
#  Transports
# =================================================================================== #
def test_usb_transport_configures_the_bridge_and_strips_the_status_bytes(env):
    pump, dev = usb_pump(env, packet=8)            # 6 data bytes per packet: replies span packets
    link = NextLink(mod.open_transport("usb", "3-3"))
    assert (3, 0xC04E) in dev.ctrl and (4, 0x0208) in dev.ctrl      # 38400 baud, 8E1
    assert words_to_text(link.read(0x0010, 15)) == "NEXT85ID CF63 NW16/NW16 80W"
    link.transport.close()
    assert dev.claimed is False


@pytest.mark.parametrize("errno, exc, text", [
    (13, PermissionError, "udev"),
    (16, mod.TransportBusy, "another program"),
    (5, OSError, "setup failed"),
])
def test_usb_transport_names_the_reason_it_cannot_open(env, errno, exc, text):
    _, dev = usb_pump(env)
    dev.claim_error = usb.core.USBError("nope", errno=errno)
    with pytest.raises(exc, match=text):
        mod.open_transport("usb", "3-3")


def test_open_transport_for_an_absent_usb_path(env):
    with pytest.raises(OSError, match="no Edwards USB device"):
        mod.open_transport("usb", "9-9")


# =================================================================================== #
#  Discovery
# =================================================================================== #
def test_discovers_a_serial_port_pump_and_never_opens_foreign_ports(env):
    serial_pump(env, "COM5")
    env.port_list.append(SimpleNamespace(device="COM3", vid=0x0403, pid=0x6001,
                                         serial_number="A1", location="", hwid="USB VID:PID=0403:6001"))
    env.ports["COM3"] = FakePump()                  # an FTDI port with some other instrument
    (dev,) = discover(env)
    assert env.opens == ["COM5"]
    assert others_kept_away("COM5") and not others_kept_away("COM3")
    d = dev.describe()
    assert d.instance_id == "edwards_next:COM5"
    assert d.hardware_id == f"EDWARDS-NEXT:{SERIAL_NO}"
    assert (d.name, d.model, d.manufacturer) == ("Edwards nEXT85ID", "NEXT85ID CF63 NW16/NW16 80W", "Edwards")
    assert d.firmware == "D39659611 A, Build: 1.1.04"
    assert d.interface.params == {"transport": "serial", "port": "COM5", "baud": 38400,
                                  "parity": "E", "slave": 1}
    assert d.primary_source == "rotor_speed" and len(d.sources) == 24
    assert env.serials["COM5"].is_open is False   # the probe closed the port
    assert "COM5" not in PORTS_IN_USE


def test_a_windows_ftdibus_port_is_recognised_by_its_hardware_id(env):
    serial_pump(env, "COM7", vid=None, pid=None,
                hwid="FTDIBUS\\VID_25CD+PID_0010+5&2D3F1A0&0&3\\0000")
    (dev,) = discover(env)
    assert dev.instance_id == "edwards_next:COM7"


def test_discovers_a_raw_usb_pump(env):
    usb_pump(env, ports=(1, 4))
    (dev,) = discover(env)
    assert dev.instance_id == "edwards_next:usb:3-1.4"
    assert dev.describe().interface.params["transport"] == "usb"


def test_a_pump_with_a_tty_is_listed_once_through_the_tty(env):
    serial_pump(env, "/dev/ttyUSB0", location="3-3:1.0")
    usb_pump(env)                                   # the same bridge seen by libusb
    env.bound.add("3-3")
    found = discover(env)
    assert [d.instance_id for d in found] == ["edwards_next:/dev/ttyUSB0"]
    assert env.claims == []                         # the raw USB device was never touched


def test_the_tty_location_alone_dedupes_when_driver_ownership_is_unknown(env):
    # e.g. an OS where is_kernel_driver_active is not implemented (reported False)
    serial_pump(env, "/dev/ttyUSB0", location="3-3:1.0")
    usb_pump(env)
    found = discover(env)
    assert [d.instance_id for d in found] == ["edwards_next:/dev/ttyUSB0"]
    assert env.claims == []


def test_a_usb_device_owned_by_an_os_driver_is_skipped(env):
    usb_pump(env)
    env.bound.add("3-3")
    assert discover(env) == []
    assert env.claims == []


def test_no_raw_usb_on_windows(env, monkeypatch):
    usb_pump(env)
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="win32"))
    assert discover(env) == []


def test_the_slave_scan_finds_a_readdressed_pump(env):
    pump = serial_pump(env, "COM5", pump=FakePump(slave=2))
    (dev,) = discover(env)
    assert dev.describe().interface.params["slave"] == 2
    assert [r[0] for r in pump.requests[:2]] == [1, 1]   # slave 1 tried (with a retry) first


def test_another_edwards_product_is_not_a_pump_and_is_not_probed_again(env):
    pump = serial_pump(env, "COM5")
    pump.set_text(0x0400, "nXDS", 4)
    assert discover(env) == []
    n = len(pump.requests)
    env.clock.advance(3600)
    assert discover(env) == []
    assert len(pump.requests) == n


def test_a_silent_pump_is_reprobed_only_after_the_backoff_then_found(env):
    pump = serial_pump(env, "COM5")
    pump.powered = False                            # bus-powered bridge, 24 V off
    assert discover(env) == []
    n = len(pump.requests)
    env.clock.advance(mod.SILENT_RETRY_S / 2)
    assert discover(env) == [] and len(pump.requests) == n   # not hammered
    pump.powered = True
    env.clock.advance(mod.SILENT_RETRY_S)
    (dev,) = discover(env)
    assert dev.describe().hardware_id == f"EDWARDS-NEXT:{SERIAL_NO}"


def test_probing_a_silent_candidate_is_cheap(env):
    pump = serial_pump(env, "COM5")
    pump.powered = False
    t0 = env.clock()
    assert discover(env) == []
    assert [r[0] for r in pump.requests] == [1, 1, 2, 3]      # retry only the first frame
    assert env.clock() - t0 <= 4 * mod.PROBE_TIMEOUT_S + 0.2


def test_access_denied_is_warned_once_and_retried(env, caplog):
    _, dev = usb_pump(env)
    dev.claim_error = usb.core.USBError("Access denied", errno=13)
    with caplog.at_level(logging.WARNING, logger="devices.edwards_next"):
        assert discover(env) == []
        env.clock.advance(mod.DENIED_RETRY_S + 1)
        assert discover(env) == []
    warnings = [r for r in caplog.records if "cannot be opened" in r.getMessage()]
    assert len(warnings) == 1 and "udev" in warnings[0].getMessage()
    dev.claim_error = None                          # permissions fixed
    env.clock.advance(mod.DENIED_RETRY_S + 1)
    assert len(discover(env)) == 1


def test_a_busy_bridge_is_retried_after_its_backoff(env):
    _, dev = usb_pump(env)
    dev.claim_error = usb.core.USBError("Resource busy", errno=16)
    assert discover(env) == []
    dev.claim_error = None
    assert discover(env) == []                      # still inside the back-off
    env.clock.advance(mod.BUSY_RETRY_S + 1)
    assert len(discover(env)) == 1


def test_discovery_skips_held_ports_and_holds_a_port_only_while_probing(env, monkeypatch):
    pump = serial_pump(env, "COM5")
    with SERIAL_LOCK:
        PORTS_IN_USE.add("COM5")                    # another driver holds it
    try:
        assert discover(env) == [] and pump.requests == []
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard("COM5")
    seen = []
    real_probe = mod.probe
    monkeypatch.setattr(mod, "probe", lambda c: (seen.append("COM5" in PORTS_IN_USE), real_probe(c))[1])
    assert len(discover(env)) == 1
    assert seen == [True] and "COM5" not in PORTS_IN_USE


def test_a_windows_access_denied_com_port_is_a_denied_verdict(env, caplog):
    """pyserial's Windows open failure is a SerialException whose text carries
    'PermissionError(13, ...)', not a PermissionError (B7): it used to read as a silent
    pump (re-probed after 15 s); it is the 'denied' verdict (30 s, warned once)."""
    from winserial_fake import access_denied
    serial_pump(env, "COM5")
    env.open_errors["COM5"] = access_denied("COM5")
    with caplog.at_level(logging.WARNING, logger="devices.edwards_next"):
        assert discover(env) == []
    verdict = EdwardsNextDevice._cache["COM5"]
    assert verdict.kind == "denied" and "Access is denied" in verdict.detail
    assert any("cannot be opened" in r.getMessage() for r in caplog.records)
    del env.open_errors["COM5"]                     # the other program let go
    env.clock.advance(mod.SILENT_RETRY_S + 1)
    assert discover(env) == []                      # still inside the 30 s back-off
    env.clock.advance(mod.DENIED_RETRY_S)
    assert len(discover(env)) == 1


def test_a_connect_waits_for_the_port_claim_and_releases_on_failure(env, monkeypatch):
    """The device claims its port before opening (serial_arbiter.PortClaim): PortBusy
    when a probe keeps it; a failed open releases the claim; a failed device's
    disconnect frees nothing it does not hold."""
    from ferrodac.core import serial_arbiter
    from ferrodac.core.serial_connect import PortBusy
    monkeypatch.setattr(serial_arbiter, "CONNECT_CLAIM_WAIT_S", 0.05)
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    opens = len(env.opens)
    assert serial_arbiter.try_claim("COM5")         # a discovery probe holds it
    try:
        with pytest.raises(PortBusy):
            dev.connect()
        assert len(env.opens) == opens
        dev.disconnect()
        assert "COM5" in PORTS_IN_USE               # the probe's claim survives
    finally:
        serial_arbiter.release("COM5")
    env.open_errors["COM5"] = OSError("could not open port 'COM5'")
    with pytest.raises(OSError):
        dev.connect()
    assert "COM5" not in PORTS_IN_USE
    del env.open_errors["COM5"]
    connected(env, dev)
    assert "COM5" in PORTS_IN_USE


def test_an_unplugged_port_is_forgotten(env):
    serial_pump(env, "COM5")
    assert len(discover(env)) == 1
    env.port_list.clear()
    assert discover(env) == []
    assert EdwardsNextDevice._cache == {}


def test_two_pumps_are_two_devices(env):
    serial_pump(env, "COM5")
    other = FakePump()
    other.set_text(0x0418, "260999999", 7)
    usb_pump(env, pump=other)
    ids = sorted(d.describe().hardware_id for d in discover(env))
    assert ids == ["EDWARDS-NEXT:260861408", "EDWARDS-NEXT:260999999"]


# =================================================================================== #
#  The device
# =================================================================================== #
def test_connect_claims_the_port_and_disconnect_releases_it(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    assert dev.status == Status.CONNECTED and "COM5" in PORTS_IN_USE
    assert discover(env) == []                      # the held port is not offered again
    dev.disconnect()
    assert dev.status == Status.DISCONNECTED and "COM5" not in PORTS_IN_USE


def test_reads_every_source_from_one_snapshot(env):
    pump = serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    pump.requests.clear()
    r = all_reads(dev)
    assert r["rotor_speed"] == (pytest.approx(1499.9, abs=0.05), 0)
    assert r["motor_power"][0] == pytest.approx(8.24, abs=0.01)
    assert r["at_speed"] == (1.0, 0) and r["accelerating"] == (1.0, 0)
    assert r["decelerating"] == (0.0, 0) and r["standby"] == (0.0, 0)
    assert r["fault"] == (0.0, 0) and r["warning"] == (0.0, 0)
    assert r["fault_code"] == (0.0, 0) and r["latched_fault_code"] == (0.0, 0)
    assert r["run_hours"][0] == pytest.approx(251.79, abs=0.01)
    assert r["start_stop_cycles"] == (47.0, 0)
    assert all(status == 0 and math.isfinite(v) for v, status in r.values())
    # status + telemetry + temperatures + counters: four block reads for 24 sources
    assert [int.from_bytes(q[2:4], "big") for q in pump.requests] == [0x0060, 0x0070, 0x0701, 0x1CC0]
    pump.requests.clear()
    env.clock.advance(1.0)                          # next cycle: counters not due yet
    all_reads(dev)
    assert [int.from_bytes(q[2:4], "big") for q in pump.requests] == [0x0060, 0x0070, 0x0701]
    assert_read_only(pump)


def test_a_modbus_exception_is_a_status_2_reading_that_keeps_the_link(env):
    pump = serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    pump.exception_next(4)
    assert dev._read(dev._sources[0]) == (pytest.approx(math.nan, nan_ok=True), 2)
    assert dev._link_healthy() is True and "Modbus exception 4" in dev.describe().last_error
    env.clock.advance(1.0)
    assert dev._read(dev._sources[0])[1] == 0
    assert dev.describe().last_error is None


def test_silence_drops_the_link_and_the_supervisor_reconnects(env):
    pump = serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    dev.reconnect_backoff = 0.0                     # BaseDevice._throttle runs on the real clock
    pump.powered = False
    value, status = dev._read(dev._sources[0])
    assert math.isnan(value) and status == 1 and dev._link_healthy() is False
    dev._supervise()                                # the poll loop's supervisor
    assert dev.status == Status.ERROR and "COM5" not in PORTS_IN_USE
    dev._supervise()                                # still silent: stays down
    pump.powered = True
    env.clock.advance(dev.reconnect_backoff + 1)
    dev._supervise()
    assert dev.status == Status.CONNECTED and "COM5" in PORTS_IN_USE
    env.clock.advance(1.0)
    assert dev._read(dev._sources[0])[1] == 0


def test_the_supervisor_waits_while_the_port_is_gone(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    env.serials["COM5"].fail = OSError("device reports readiness to read but returned no data")
    dev._read(dev._sources[0])
    dev._supervise()
    env.port_list.clear()                           # unplugged
    opens = len(env.opens)
    env.clock.advance(60)
    dev._supervise()
    assert len(env.opens) == opens and dev.status == Status.ERROR


def test_a_reconnect_refuses_a_different_pump_on_the_same_port(env):
    pump = serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    pump.powered = False
    dev._read(dev._sources[0])
    dev._supervise()
    pump.powered = True
    pump.set_text(0x0418, "260999999", 7)           # someone swapped pumps
    env.clock.advance(dev.reconnect_backoff + 1)
    dev._supervise()
    assert dev.status == Status.ERROR
    assert "not 260861408" in dev.describe().last_error
    assert "COM5" not in PORTS_IN_USE


def test_usb_device_end_to_end(env):
    pump, usbdev = usb_pump(env)
    (dev,) = discover(env)
    connected(env, dev)
    assert usbdev.claimed and "usb:3-3" in PORTS_IN_USE
    assert dev._read(dev._sources[0])[0] == pytest.approx(1499.9, abs=0.05)
    usbdev.unplugged = True
    env.clock.advance(1.0)
    assert dev._read(dev._sources[0])[1] == 1
    dev._supervise()
    assert dev.status == Status.ERROR and dev._port_present() is False
    usbdev.unplugged = False
    env.clock.advance(dev.reconnect_backoff + 1)
    dev._supervise()
    assert dev.status == Status.CONNECTED
    dev.disconnect()
    assert "usb:3-3" not in PORTS_IN_USE and usbdev.claimed is False
    assert_read_only(pump)


def test_check_identifies_an_idle_pump_and_releases_it(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    res = dev.check()
    assert res.ok and SERIAL_NO in res.summary and res.sources == 24
    assert "COM5" not in PORTS_IN_USE and dev._link_healthy() is False


def test_check_on_a_streaming_pump_reports_its_state_without_reopening(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    connected(env, dev)
    all_reads(dev)
    opens = len(env.opens)
    res = dev.check()
    assert res.ok and "at speed" in res.summary and len(env.opens) == opens


def test_check_reports_why_it_failed(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    env.open_errors["COM5"] = PermissionError("access denied")
    res = dev.check()
    assert not res.ok and "access denied" in res.summary


# =================================================================================== #
#  Tags
# =================================================================================== #
def _tagged(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    tags = []
    dev.set_tag_sink(tags.append)
    connected(env, dev)
    return dev, env.ports["COM5"], tags


def _cycle(env, dev):
    env.clock.advance(1.0)
    dev._read(dev._sources[0])


def test_the_first_snapshot_is_a_baseline(env):
    dev, pump, tags = _tagged(env)
    _cycle(env, dev)
    assert tags == []


def test_a_fault_tags_critical_when_it_appears_and_info_when_it_clears(env):
    dev, pump, tags = _tagged(env)
    _cycle(env, dev)
    pump.regs[0x0064] = 0x8000                      # acceleration timeout
    pump.regs[0x0063] = 0x8000
    _cycle(env, dev)
    (t,) = tags
    assert (t.kind, t.severity, t.origin_kind, t.immutable) == ("alarm", "critical", "device", True)
    assert t.label == "Turbo fault: acceleration timeout (pump seized / overload)"
    assert t.origin_id == dev.data_id and t.scope == f"device:{dev.data_id}"
    assert dev._read(next(s for s in dev._sources if s.id == "fault")) == (1.0, 0)
    pump.regs[0x0064] = 0
    _cycle(env, dev)
    assert tags[-1].severity == "info" and "cleared" in tags[-1].label


def test_a_warning_tags_warn(env):
    dev, pump, tags = _tagged(env)
    _cycle(env, dev)
    pump.regs[0x0062] = 0x0020
    _cycle(env, dev)
    assert [(t.severity, t.label) for t in tags] == [("warn", "Turbo warning: motor temperature high")]


def test_a_run_state_change_tags_once_it_has_held_for_two_snapshots(env):
    dev, pump, tags = _tagged(env)
    _cycle(env, dev)
    pump.regs[0x0060] = 0x0001                      # decelerating
    _cycle(env, dev)
    assert tags == []                               # one snapshot is not yet a change
    _cycle(env, dev)
    pump.regs[0x0060] = 0x00BA                      # a single-snapshot blip back
    _cycle(env, dev)
    pump.regs[0x0060] = 0x0001
    _cycle(env, dev)
    _cycle(env, dev)
    assert [t.label for t in tags] == ["Turbo decelerating"]
    assert tags[0].payload["status01"] == 1


def test_a_tag_sink_that_raises_never_breaks_acquisition(env):
    serial_pump(env, "COM5")
    (dev,) = discover(env)
    dev.set_tag_sink(lambda m: 1 / 0)
    connected(env, dev)
    pump = env.ports["COM5"]
    _cycle(env, dev)
    pump.regs[0x0064] = 0x0004
    _cycle(env, dev)
    assert dev._read(dev._sources[0])[1] == 0


# =================================================================================== #
#  Registration
# =================================================================================== #
def test_driver_registers_and_exposes_no_sinks():
    from ferrodac.core.registry import load_builtin_drivers
    drivers = {d.driver: d for d in load_builtin_drivers()}
    assert drivers["edwards_next"] is EdwardsNextDevice
    assert EdwardsNextDevice.discoverable and EdwardsNextDevice.reconnectable
    dev = EdwardsNextDevice(mod.PumpInfo(mod.Candidate("serial", "COM5"), 1,
                                         PumpIdentity("nEXT-P1", serial=SERIAL_NO)))
    assert dev.describe().sinks == []
    assert {s.dtype for s in dev.describe().sources} == {"float", "bool"}


# -- Windows: a pump attached without a driver (user report on 1.0.1) -------------------

WIN_IID = "USB\\VID_25CD&PID_0010\\FT7K2L9Q"


@pytest.fixture
def win(env, monkeypatch):
    """Windows, with a fake PnP enumerator: ``win["list"]`` is what it returns (or an
    exception to raise), ``win["calls"]`` how often discovery consulted it."""
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(mod, "_pnp_next", 0.0)
    monkeypatch.setattr(mod, "_pnp_warned", set())
    state = {"list": [], "calls": 0}

    def fake():
        state["calls"] += 1
        if isinstance(state["list"], Exception):
            raise state["list"]
        return list(state["list"])

    monkeypatch.setattr(mod, "windows_driverless_devices", fake)
    return state


def test_a_driverless_pump_on_windows_is_reported_once_with_the_fix(win, env, caplog):
    win["list"] = [(WIN_IID, 28)]
    with caplog.at_level(logging.INFO, logger="devices.edwards_next"):
        assert discover(env) == []                      # no COM port: nothing to probe
        assert win["calls"] == 1
        warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1
        assert WIN_IID in warns[0] and "no driver installed" in warns[0]
        assert "catalog.update.microsoft.com" in warns[0]
        assert "Edwards nEXT Turbo Pump" in warns[0] and "Update driver" in warns[0]
        discover(env)                                   # inside the 30 s window: not asked
        assert win["calls"] == 1
        env.clock.advance(mod.PNP_CHECK_S + 1)
        discover(env)                                   # asked again, not warned again
        assert win["calls"] == 2
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        win["list"] = []                                # the driver got installed
        env.clock.advance(mod.PNP_CHECK_S + 1)
        assert discover(env) == []
        infos = [r.getMessage() for r in caplog.records
                 if r.levelno == logging.INFO and WIN_IID in r.getMessage()]
        assert infos and "now has a driver" in infos[-1]
        env.clock.advance(mod.PNP_CHECK_S + 1)
        win["list"] = [(WIN_IID, 28)]                   # unplugged and back: warned again
        discover(env)
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_the_driver_check_is_off_elsewhere_and_a_failure_never_blocks_discovery(
        env, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(mod, "_pnp_next", 0.0)
    monkeypatch.setattr(mod, "_pnp_warned", set())
    monkeypatch.setattr(mod, "windows_driverless_devices", lambda: calls.append(1) or [])
    serial_pump(env, "COM5")
    assert len(discover(env)) == 1
    assert calls == []                                  # Linux: never consulted
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="win32"))

    def boom():
        raise OSError("SetupAPI unavailable")

    monkeypatch.setattr(mod, "windows_driverless_devices", boom)
    with caplog.at_level(logging.DEBUG, logger="devices.edwards_next"):
        env.clock.advance(3600)
        assert len(discover(env)) == 1                  # a pump with a driver still shows
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("driver check failed" in r.getMessage() for r in caplog.records)


def test_windows_driverless_devices_is_inert_without_setupapi(monkeypatch):
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="win32"))
    assert mod.windows_driverless_devices() == []       # no ctypes.windll here
    monkeypatch.setattr(mod, "sys", SimpleNamespace(platform="linux"))
    assert mod.windows_driverless_devices() == []
    assert mod.check_windows_drivers() == []
