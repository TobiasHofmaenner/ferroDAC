"""Extech SDL200 driver against recordings of a real meter and a simulated one.

``RECORDED_START`` and ``RECORDED_NOISE`` were recorded on a real SDL200 on 2026-12-23
(seconds, bytes as they came in): the first bytes after opening the port, and the 4 s in
which another program reconfigured the port and took part of the bytes.

``FakeMeter`` sends what docs/extech-sdl200-driver.md describes, at the measured pace;
what no real meter was seen to send yet (°F, a minus, whole degrees, below range) is
built from Extech's protocol sheet. ``FakeSerial`` delivers a stream byte by byte on the
driver's fake monotonic clock. The device tests take the bytes in on the test's own
thread (``Stepped``); the reader thread itself runs in the pseudo-terminal tests at the
end, through real pyserial and in real time.
"""

import errno
import importlib
import itertools
import math
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from faults import fake_clock
from port_looks import others_kept_away

import ferrodac.devices.extech_sdl200 as mod
from ferrodac.core.device import Status
from ferrodac.core.reading import (STATUS_FAILED, STATUS_NO_SENSOR, STATUS_OK,
                                   STATUS_UNDERRANGE)
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK
from ferrodac.core.uncertainty import FloorRel, Spec
from ferrodac.devices.extech_sdl200 import (SDL200, Assembler, Message, MeterInfo, NoData,
                                            SDL200Device, decode_message, hardware_ident,
                                            listen)
from ferrodac.devices.uncertainty_specs import K_RECT, sdl200_uncertainty

PORT = "/dev/ttyUSB0"

RECORDED_START = [
    (0.0201, "000d"), (0.0604, "0234323031303130"), (0.0805, "303030181818180d"),
    (0.2415, "023433303130313030303018"), (0.2617, "1818180d"), (0.4225, "02"),
    (0.4426, "34343031303130303030181818180d"), (0.8057, "023431303130313030"),
    (0.8258, "3030303139370d"), (1.0077, "0234323031303130303030181818180d"),
]
RECORDED_NOISE = [
    (0.011, "0234313031303130303030303137390d"), (0.212, "0234323031303130303030181818180d"),
    (0.362, "00" * 34), (0.412, "000000"), (0.563, "00" * 36), (0.613, "00"), (0.914, "00"),
    (0.964, "00" * 39), (1.114, "00" * 34), (1.165, "000000"), (1.315, "00" * 37),
    (1.516, "00" * 37), (1.867, "0234313031303130"), (1.918, "303030303137390d"),
    (2.068, "3031303130303030181818180d"), (2.269, "0231303130303030181818180d"),
    (2.419, "0234343031"), (2.470, "303130303030181818180d"),
    (2.821, "023431303130310018c018c018c018c098e018f018c0981ef0"),
    (3.021, "80600f180f00474c984c98983030181818180d"), (3.172, "023433303130313030"),
    (3.222, "3030181818180d"), (3.373, "02343430313031303030301818"), (3.423, "18180d"),
    (3.774, "0234313031303130303030303138300d"), (3.924, "343230313031303030"),
    (3.974, "181818180d"), (4.125, "3030303018181818"), (4.175, "0d"),
    (4.326, "1880600f600f00870618c098e018c018c018c018c018f070e060c060c060f3c0"),
]


def raw(channel=1, digits=b"00000187", unit=b"01", sign=b"0", decimals=b"1") -> bytes:
    return b"\x024%d" % channel + unit + sign + decimals + digits + b"\r"


NO_SENSOR = b"0000" + b"\x18" * 4
BELOW = b"0000" + b"\x19" * 4


def lows(message: bytes) -> int:
    """How often the line goes low while ``message`` is sent at 9600 8N1: a port set to a
    much faster rate hands over one 00 for each."""
    count, prev = 0, 1
    for byte in message:
        for bit in (0, *((byte >> i) & 1 for i in range(8)), 1):
            count += prev == 1 and bit == 0
            prev = bit
    return count


# -- the simulated meter --------------------------------------------------------------- #
class FakeMeter:
    """The meter: what each channel shows (°C; None: no sensor; a bytes value: sent as
    is), and its messages one after the other at the measured pace."""

    STEPS = (0.20, 0.20, 0.15, 0.39)         # to channel 2, 3, 4 and back to 1

    def __init__(self, t1=18.7, t2=None, t3=None, t4=None):
        self.shows = {1: t1, 2: t2, 3: t3, 4: t4}
        self.sends = (1, 2, 3, 4)            # channels that send at all
        self.fahrenheit = False
        self.on = True

    def message(self, channel: int) -> bytes:
        shown = self.shows[channel]
        unit = b"02" if self.fahrenheit else b"01"
        if shown is None:
            return raw(channel, NO_SENSOR, unit)
        if isinstance(shown, bytes):
            return raw(channel, shown, unit)
        value = shown * 9 / 5 + 32 if self.fahrenheit else shown
        decimals = 0 if abs(value) >= 1000 else 1
        return raw(channel, b"%08d" % round(abs(value) * 10 ** decimals), unit,
                   b"1" if value < 0 else b"0", b"%d" % decimals)

    def stream(self, start: float):
        """(arrival time, byte), endless; nothing is sent while the meter is off."""
        t = start + 0.05
        for step, channel in zip(itertools.cycle(self.STEPS), itertools.cycle((1, 2, 3, 4)),
                                 strict=False):
            if self.on and channel in self.sends:
                for i, byte in enumerate(self.message(channel)):
                    yield t + i / 960, byte
            else:
                yield t, None
            t += step


def playback(chunks, start: float):
    for t, data in chunks:
        for byte in bytes.fromhex(data) if isinstance(data, str) else data:
            yield start + t, byte


class FakeSerial:
    """A pyserial port with ``stream`` on the other end, on the fake clock."""

    port = PORT

    def __init__(self, stream, clock):
        self.clock = clock
        self.stream = iter(stream)
        self.ahead = next(self.stream, None)
        self.pending = bytearray()
        self.is_open = True
        self.fail = None                     # an exception every read raises
        self.wrong_speed = False             # another program has changed the port's rate

    def _arrived(self) -> None:
        while self.ahead is not None and self.ahead[0] <= self.clock():
            if self.ahead[1] is not None:
                self.pending += (b"\0" * lows(bytes([self.ahead[1]])) if self.wrong_speed
                                 else bytes([self.ahead[1]]))
            self.ahead = next(self.stream, None)

    @property
    def in_waiting(self) -> int:
        self._arrived()
        return len(self.pending)

    def read(self, size: int = 1) -> bytes:
        if self.fail is not None:
            raise self.fail
        self._arrived()
        if not self.pending:                 # wait for the next byte, or the timeout
            due = self.clock() + mod.PORT_TIMEOUT_S
            if self.ahead is not None and self.ahead[0] <= due:
                self.clock.set(self.ahead[0])
                self._arrived()
            else:
                self.clock.set(due)
        out, self.pending = bytes(self.pending[:size]), self.pending[size:]
        return out

    def write(self, data) -> int:
        raise AssertionError(f"the driver wrote {data!r} to the port")

    def close(self) -> None:
        self.is_open = False


class Stepped(SDL200):
    """The controller without its thread: the test takes the bytes in with ``run``."""

    def start(self) -> None:
        pass

    def run(self, seconds: float) -> None:
        end = time_of(self)() + seconds
        while time_of(self)() < end and self.error is None:
            try:
                self.pump()
            except OSError as exc:           # as SDL200._run does
                self.error = exc

    def wait_round(self, timeout: float) -> set:
        end = time_of(self)() + timeout
        while time_of(self)() < end and len(self._heard) < 4 and self.error is None:
            self.run(0.05)
        return super().wait_round(0)


def time_of(meter):
    return meter.ser.clock


@pytest.fixture
def env(monkeypatch):
    """One meter on PORT behind a patched _open_serial and port list. Devices built with
    _device() are disconnected at teardown; the shared port registry must end clean."""
    clock = fake_clock(monkeypatch, mod)
    meter = FakeMeter()
    lines: dict = {PORT: meter.stream}       # port -> stream(start)
    busy: set = set()
    opened: list = []
    serials: list = []

    def open_serial(port):
        if port in busy:
            raise OSError(errno.EBUSY, "Device or resource busy")
        if port not in lines:
            raise OSError(errno.ENOENT, "No such file")
        opened.append(port)
        serials.append(FakeSerial(lines[port](clock()), clock))
        return serials[-1]

    infos = [SimpleNamespace(device=PORT, serial_number="FT9XK2", location="1-1.2:1.0")]
    monkeypatch.setattr(mod, "_open_serial", open_serial)
    monkeypatch.setattr(mod, "discovery_ports", lambda: list(infos))
    monkeypatch.setattr(mod, "SDL200", Stepped)
    monkeypatch.setattr(SDL200Device, "_cache", {})
    e = SimpleNamespace(meter=meter, lines=lines, busy=busy, opened=opened, serials=serials,
                        infos=infos, clock=clock, devices=[], tags=[])
    yield e
    for dev in e.devices:
        dev.disconnect()
    assert all(not s.is_open for s in serials), "a port was left open"
    with SERIAL_LOCK:
        assert not {p for p in PORTS_IN_USE if p in lines}, "a port was left claimed"


def _device(env, connect=True) -> SDL200Device:
    dev = SDL200Device(MeterInfo(PORT, "FT9XK2"))
    env.devices.append(dev)
    dev.set_tag_sink(env.tags.append)
    if connect:
        dev.connect()
    return dev


def _run(dev, seconds: float) -> None:
    dev._meter.run(seconds)


def _read(dev) -> list:
    """One poll cycle: (value, status) of T1..T4."""
    return [dev._read(s) for s in dev._sources]


def _nan(pair, status) -> bool:
    return math.isnan(pair[0]) and pair[1] == status


def _feed(assembler, chunks) -> list:
    return [m for t, h in chunks for m in assembler.feed(bytes.fromhex(h), 100.0 + t)]


# -- messages --------------------------------------------------------------------------- #

def test_the_recorded_messages_of_a_real_meter():
    got = _feed(Assembler(), RECORDED_START)
    assert got == [Message(2, "°C", None, mod.NO_SENSOR), Message(3, "°C", None, mod.NO_SENSOR),
                   Message(4, "°C", None, mod.NO_SENSOR), Message(1, "°C", 19.7),
                   Message(2, "°C", None, mod.NO_SENSOR)]


@pytest.mark.parametrize("message,celsius", [
    (raw(1, b"00000236"), 23.6),
    (raw(3, b"00000052", sign=b"1"), -5.2),
    (raw(2, b"00001204", unit=b"02", decimals=b"0"), (1204 - 32) * 5 / 9),
    (raw(4, b"00001204", decimals=b"0"), 1204.0),
    (raw(1, b"00000320", unit=b"02"), 0.0),
    (raw(1, b"00000400", unit=b"02", sign=b"1"), -40.0),
    (raw(1, b"00000000"), 0.0),
])
def test_every_number_form_reads_in_celsius(message, celsius):
    decoded = decode_message(message)
    assert decoded is not None and decoded.gap == ""
    assert decoded.celsius == pytest.approx(celsius)


def test_minus_zero_is_zero():
    assert math.copysign(1, decode_message(raw(1, b"00000000", sign=b"1")).celsius) == 1


@pytest.mark.parametrize("digits,gap", [(NO_SENSOR, mod.NO_SENSOR), (BELOW, mod.UNDER_RANGE)])
@pytest.mark.parametrize("unit", [b"01", b"02"])
def test_a_channel_without_a_number_says_why_and_has_no_value(digits, gap, unit):
    decoded = decode_message(raw(2, digits, unit))
    assert decoded.gap == gap and decoded.value is None and math.isnan(decoded.celsius)


@pytest.mark.parametrize("bad", [
    raw()[:-1], raw() + b"\r", b"",                          # not 16 bytes
    b"\x01" + raw()[1:], raw()[:-1] + b"\n",                 # start and end byte
    raw().replace(b"\x024", b"\x023"),                       # message format version 1
    raw(0, b"23161530"),                                     # the clock message
    raw(5), raw(9),
    raw(unit=b"03"), raw(unit=b"B2"), raw(unit=b"00"),       # %, µT, no unit
    raw(sign=b"2"), raw(decimals=b"2"), raw(decimals=b"3"),  # not on this meter
    raw(digits=b"0000018 "), raw(digits=b"000001\x187"),
    raw(digits=b"0000\x18\x18\x18\x19"), raw(digits=b"0000\x18\x18\x187"),
    raw(digits=b"0001" + b"\x18" * 4), raw(digits="0000018\xb2".encode("latin-1")),
    raw(digits=b"00020000"), raw(digits=b"00002010", sign=b"1"),     # 2000 and -201 °C
    raw(digits=b"00001701", decimals=b"0"), raw(digits=b"10000187"),
])
def test_anything_else_is_dropped(bad):
    assert decode_message(bad) is None


def test_what_a_single_damaged_byte_can_change_unnoticed():
    """There is no checksum: a byte damaged into another one the meter can send is a
    different, perfectly good message. That is not only a digit but also the channel, the
    unit, the sign and the decimals. This pins the whole list, and that no other damage
    to a single byte gets through."""
    good = raw(1, b"00000187")
    read = {}
    for i in range(len(good)):
        for byte in range(256):
            message = decode_message(good[:i] + bytes([byte]) + good[i + 1:])
            if byte != good[i] and message is not None:
                read.setdefault(i, {})[chr(byte)] = (message.channel, message.unit,
                                                     message.value)
    digits = {i: read.pop(i) for i in range(7, 15) if i in read}
    assert read == {
        2: {"2": (2, "°C", 18.7), "3": (3, "°C", 18.7), "4": (4, "°C", 18.7)},
        4: {"2": (1, "°F", 18.7)},
        5: {"1": (1, "°C", -18.7)},
        6: {"0": (1, "°C", 187.0)},
    }
    # 1000 °C at the most from the fifth digit; the three before it leave the range
    assert set(digits) == {10, 11, 12, 13, 14} and set(digits[10]) == {"1"}
    assert all(set(changed) <= set("0123456789") for changed in digits.values())


# -- the stream -------------------------------------------------------------------------- #

def test_two_messages_run_together_are_both_read():
    got = Assembler().feed(raw(1) + raw(2, b"00000201"), 100.0)
    assert [(m.channel, m.celsius) for m in got] == [(1, 18.7), (2, 20.1)]


@pytest.mark.parametrize("cut", range(16))
def test_a_message_cut_at_either_end_is_dropped_and_the_next_one_read(cut):
    good = raw(2, b"00000201")
    for stream in (raw(1)[:cut] + good, raw(1)[16 - cut:] + good):
        assert [m.channel for m in Assembler().feed(stream, 100.0)] == [2]
        one_by_one = Assembler()
        got = [m for i, b in enumerate(stream) for m in one_by_one.feed(bytes([b]), 100 + i / 960)]
        assert [m.channel for m in got] == [2]


@pytest.mark.parametrize("cut", range(1, 16))
def test_the_head_of_one_message_never_takes_the_tail_of_another(cut):
    """Channel 1's head and channel 2's tail add up to 16 perfect bytes: 18.7 °C on a
    channel that has 20.1. Only the time between them (0.16 s or more) gives it away."""
    head, tail = raw(1)[:cut], raw(2, b"00000201")[cut:]
    assembler = Assembler()
    assert assembler.feed(head, 100.0) == []
    assert assembler.feed(tail, 100.16) == []
    assert [m.channel for m in assembler.feed(raw(3), 100.35)] == [3]
    assert len(Assembler().feed(raw(1), 100.0)) == 1                 # and one chunk is fine
    two = Assembler()
    assert two.feed(raw(1)[:cut], 100.0) == [] and len(two.feed(raw(1)[cut:], 100.05)) == 1


def test_the_recorded_disturbance_yields_only_true_readings():
    """4 s in which another program changed the port's speed and took part of the bytes:
    what is left is T1 at 17.9-18.0 °C and T2-T4 without a sensor, and nothing else."""
    got = _feed(Assembler(), RECORDED_NOISE)
    assert [(m.channel, m.value) for m in got] == [
        (1, 17.9), (2, None), (1, 17.9), (4, None), (3, None), (4, None), (1, 18.0)]


def test_a_port_at_the_wrong_speed_delivers_what_was_recorded():
    assert {lows(raw(c, NO_SENSOR)) for c in (2, 3, 4)} == {37}      # as recorded
    assert lows(raw(1, b"00000170")) == 39


# -- discovery -------------------------------------------------------------------------- #

def test_listen_finds_the_meter_within_one_round(env):
    t0 = env.clock()
    assert listen(PORT).kind == "meter"
    assert env.clock() - t0 < 1.1
    assert env.serials[0].is_open is False


@pytest.mark.parametrize("pace", [1.0, 1.1])
def test_listen_finds_the_meter_whenever_it_starts(env, pace):
    """Opened at any point of the meter's round, also in the middle of a message, and at
    the slowest pace recorded (a round of 1.0 s with a pause of 0.43 s)."""
    env.meter.STEPS = tuple(step * pace for step in FakeMeter.STEPS)
    def late(offset):
        return lambda start: ((t - offset, b) for t, b in env.meter.stream(start)
                              if t - offset >= start)
    for i in range(48):
        env.lines[PORT] = late(i * 0.94 * pace / 48 + 0.003)
        assert listen(PORT).kind == "meter", i


@pytest.mark.parametrize("stream,kind,at_most", [
    ([], "silent", 0.7),
    ([(0.01, b"\x00\x0d")], "silent", 0.7),                    # the stray bytes of an open
    ([(i / 5, b"\0" * 37) for i in range(20)], "silent", 0.7),  # a port at a wrong speed
    # a BPG400: nine bytes every 20 ms (manual example frame)
    ([(i / 50, bytes([7, 5, 0, 0, 242, 48, 20, 10, 69])) for i in range(200)], "foreign", 0.3),
    ([(i / 2, b"+1.234E-05,0\r\n") for i in range(20)], "foreign", 0.7),
    # an Extech or Lutron gaussmeter and a humidity meter: same format, other unit
    ([(i / 2, raw(1, b"00000052", unit=b"B2")) for i in range(20)], "unsure", 0.7),
    ([(i / 2, raw(1 + i % 2, unit=(b"01", b"04")[i % 2])) for i in range(20)], "unsure", 1.9),
    # a three-channel and a one-channel thermometer of the same make
    ([(i / 4, raw(1 + i % 3)) for i in range(20)], "unsure", 1.9),
    ([(i / 2, raw(1)) for i in range(20)], "unsure", 1.9),
])
def test_listen_mistakes_nothing_else_for_the_meter(env, stream, kind, at_most):
    env.lines[PORT] = lambda start: playback(stream, start)
    t0 = env.clock()
    verdict = listen(PORT)
    assert verdict.kind == kind and verdict.info is None
    assert env.clock() - t0 <= at_most                         # others wait for the port
    assert env.serials[0].is_open is False


@pytest.mark.parametrize("first", range(12))
@pytest.mark.parametrize("round_s", [0.94, 2.0, 5.0])
def test_a_twelve_channel_logger_is_not_taken_for_the_meter(env, first, round_s):
    """The Lutron BTM-4208SD sends the same message for channels 1-9, A, B, C (its manual,
    p. 23): the first four alone look like an SDL200. Wherever the listening begins, it
    must neither be offered as one nor be written off for good, and what it sends is
    read off its channels."""
    def message(i):
        return raw()[:2] + b"123456789ABC"[i:i + 1] + raw()[3:]
    env.lines[PORT] = lambda start: playback(
        [(0.05 + k * round_s / 12, message((first + k) % 12)) for k in range(100)], start)
    verdict = listen(PORT)
    assert verdict.kind == "unsure" and verdict.info is None
    assert set(verdict.channels) - {1, 2, 3, 4}


def test_a_twelve_channel_logger_read_late_is_not_the_meter_either(env):
    """A computer that stalls hands over a whole round, and the next, in one read: the
    first four channels are complete and begin again, but not without a fifth."""
    env.lines[PORT] = lambda start: playback(
        [(0.05, raw()[:2] + b"123456789ABC"[k % 12:k % 12 + 1] + raw()[3:])
         for k in range(24)], start)
    assert listen(PORT).kind == "unsure"


def test_a_twelve_channel_logger_is_logged_with_its_channels(env, caplog):
    env.lines[PORT] = lambda start: playback(
        [(k / 12, raw()[:2] + b"123456789ABC"[k % 12:k % 12 + 1] + raw()[3:])
         for k in range(100)], start)
    with caplog.at_level("INFO", logger="ferrodac.extech_sdl200"):
        assert SDL200Device.discover() == []
    (record,) = caplog.records
    assert "channels [1, 2, 3, 4, 5]" in record.getMessage()


def test_four_channels_count_only_once_the_round_begins_again(env):
    """All four and then silence: whether a fifth would have come, nobody heard. Not
    offered now, listened to again."""
    env.lines[PORT] = lambda start: playback(
        [(0.05 + i / 5, raw(c)) for i, c in enumerate((1, 2, 3, 4))], start)
    assert listen(PORT) == mod.Verdict("unsure", channels=(1, 2, 3, 4))


def test_a_busy_port_is_no_verdict_and_a_missing_one_is_retried(env):
    env.busy.add(PORT)
    with pytest.raises(OSError):
        listen(PORT)
    assert SDL200Device.discover() == [] and SDL200Device._cache == {}
    env.busy.clear()
    assert len(SDL200Device.discover()) == 1                   # the very next pass
    assert listen("/dev/ttyUSB7").kind == "unavailable"


def test_discover_identifies_caches_and_forgets(env):
    found = SDL200Device.discover()
    assert [d.instance_id for d in found] == [f"sdl200:{PORT}"]
    assert others_kept_away(PORT)
    desc = found[0].describe()
    assert desc.hardware_id == "SDL200:FT9XK2"
    assert (desc.manufacturer, desc.model) == ("Extech", "SDL200")
    assert [(s.id, s.name, s.unit) for s in desc.sources] == [
        ("t1", "T1", "°C"), ("t2", "T2", "°C"), ("t3", "T3", "°C"), ("t4", "T4", "°C")]
    assert list(desc.sinks) == []
    assert len(SDL200Device.discover()) == 1 and len(env.opened) == 1       # cached
    env.infos.clear()                                          # the cable is unplugged
    assert SDL200Device.discover() == [] and SDL200Device._cache == {}


def test_a_meter_switched_on_later_is_found_but_another_instrument_is_left_alone(env):
    env.meter.on = False
    env.lines["/dev/ttyUSB1"] = lambda start: playback([(0.01, bytes(range(65, 90)) * 4)], start)
    env.infos.append(SimpleNamespace(device="/dev/ttyUSB1", serial_number="", location=None))
    assert SDL200Device.discover() == []
    assert sorted(env.opened) == [PORT, "/dev/ttyUSB1"]
    env.meter.on = True
    assert SDL200Device.discover() == [] and len(env.opened) == 2           # not yet due
    env.clock.advance(mod.PROBE_RETRY_S)
    assert [d.instance_id for d in SDL200Device.discover()] == [f"sdl200:{PORT}"]
    assert env.opened.count("/dev/ttyUSB1") == 1


def test_discover_skips_a_port_another_driver_holds(env):
    with SERIAL_LOCK:
        PORTS_IN_USE.add(PORT)
    try:
        assert SDL200Device.discover() == [] and env.opened == []
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard(PORT)


def test_the_same_format_from_fewer_channels_is_logged_once(env, caplog):
    env.meter.sends = (1, 2)
    with caplog.at_level("INFO", logger="ferrodac.extech_sdl200"):
        for _ in range(3):
            assert SDL200Device.discover() == []
            env.clock.advance(mod.PROBE_RETRY_S)
    assert len(env.opened) == 3
    assert [r.getMessage() for r in caplog.records if "channels [1, 2]" in r.getMessage()] \
        and len(caplog.records) == 1


def test_hardware_ident():
    info = MeterInfo(PORT)
    assert hardware_ident(info) == PORT                        # an adapter without a serial
    info.usb_serial = "FT4X"
    assert hardware_ident(info) == "FT4X"
    info.usb_interface = "2"                                   # port C of a quad adapter
    assert hardware_ident(info) == "FT4X:if2"


class _StreamSerial:
    """A port on which the meter keeps sending, whoever listens and at whatever speed.
    For the other drivers' probes: reads return at once, a line that never comes ends
    after a round (the read timeout)."""

    def __init__(self, port=None, *args, **kwargs):
        self.port, self.is_open, self.timeout = port, True, kwargs.get("timeout")
        self.stream = itertools.cycle(b"".join(FakeMeter(20.1, None, 104.6, -3.0).message(c)
                                               for c in (1, 2, 3, 4)))

    in_waiting = 16

    def read(self, size=1):
        return bytes(itertools.islice(self.stream, size))

    def read_until(self, expected=b"\n", size=None):
        out = bytearray()
        while not out.endswith(expected) and len(out) < 64:
            out += self.read(1)
        return bytes(out)

    def write(self, data):
        return len(data)                                       # reaches nobody

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass

    reset_output_buffer = flush

    def close(self):
        self.is_open = False


@pytest.mark.parametrize("name", ["tpg256a", "qms200", "modbus_temp", "lsc", "lsa31",
                                  "keithley6221", "inficon_bpg400"])
def test_no_other_driver_takes_the_meter_for_its_own_instrument(name, monkeypatch):
    serial = pytest.importorskip("serial")
    from ferrodac.core import serial_connect
    other = importlib.import_module(f"ferrodac.devices.{name}")

    class Quick:                                               # their pauses, cut short
        def __getattr__(self, attr):
            return getattr(time, attr)

        @staticmethod
        def sleep(seconds):
            time.sleep(min(seconds, 0.001))
    monkeypatch.setattr(serial, "Serial", _StreamSerial)
    monkeypatch.setattr(other, "time", Quick())
    monkeypatch.setattr(serial_connect, "time", Quick())
    if name == "inficon_bpg400":
        assert other.listen("COM_X").kind == "foreign"
    else:
        assert other.probe_port("COM_X") is None


# -- connect and read ------------------------------------------------------------------- #

def test_connect_claims_the_port_and_disconnect_releases_it(env):
    dev = _device(env)
    assert dev.status == Status.CONNECTED and PORT in PORTS_IN_USE
    assert SDL200Device.discover() == [] and len(env.opened) == 1       # ours: not probed
    dev.disconnect()
    assert PORT not in PORTS_IN_USE and env.serials[0].is_open is False


@pytest.mark.parametrize("stream,why", [
    ([], "switched off"),
    ([(0.01, b"\0\x0d")], "switched off"),
    ([(i / 5, b"\0" * 37) for i in range(40)], "changed the port's settings"),
])
def test_connect_without_a_message_fails_says_why_and_frees_the_port(env, stream, why):
    env.lines[PORT] = lambda start: playback(stream, start)
    dev = _device(env, connect=False)
    with pytest.raises(NoData, match=why):
        dev.connect()
    assert dev.status == Status.ERROR and PORT not in PORTS_IN_USE
    env.lines[PORT] = env.meter.stream
    dev.connect()                                               # and it can still connect
    assert dev.status == Status.CONNECTED


def test_connect_to_a_busy_port_raises_busy_and_frees_the_claim(env):
    from ferrodac.core.serial_connect import port_busy
    dev = _device(env, connect=False)
    env.busy.add(PORT)
    with pytest.raises(OSError) as info:
        dev.connect()
    assert port_busy(info.value) and PORT not in PORTS_IN_USE    # the manager retries it


def test_a_port_that_fails_during_the_connect_says_what_failed(env):
    dev = _device(env, connect=False)
    real = env.lines[PORT]

    def broken(start):
        yield from itertools.islice(real(start), 20)
        raise OSError(errno.EIO, "Input/output error")
    env.lines[PORT] = broken
    with pytest.raises(OSError, match="Input/output error"):
        dev.connect()
    assert dev.status == Status.ERROR and PORT not in PORTS_IN_USE


def test_polling_is_not_faster_than_the_meter(env):
    """At a higher rate one message would be stored as two measurements."""
    dev = _device(env)
    dev.set_rate_hz(10.0)
    assert dev.describe().rate_hz == 1.0
    polls = []
    for _ in range(40):
        polls.append([dev._meter._heard[c][1] for c in (1, 2, 3, 4)])
        _run(dev, 1.0 / dev.describe().rate_hz)
    assert all(new > old for a, b in itertools.pairwise(polls)
               for old, new in zip(a, b, strict=True))


def test_the_first_poll_after_a_connect_has_every_channel(env):
    env.meter.shows = {1: 18.7, 2: None, 3: 1204.0, 4: -5.2}
    got = _read(_device(env))
    assert got[0] == (18.7, STATUS_OK) and got[2] == (1204.0, STATUS_OK)
    assert got[3] == (-5.2, STATUS_OK) and _nan(got[1], STATUS_NO_SENSOR)


def test_changing_the_unit_on_the_meter_changes_nothing(env):
    env.meter.shows[2] = -12.0
    dev = _device(env)
    before = _read(dev)
    env.meter.fahrenheit = True
    for _ in range(12):                                         # also halfway through a round
        _run(dev, 0.1)
        for (value, status), (was, _) in zip(_read(dev)[:2], before[:2], strict=True):
            assert status == STATUS_OK and value == pytest.approx(was, abs=0.06)
    assert "displays °F" in dev.check().summary
    assert all(s.unit == "°C" for s in dev.describe().sources)


def test_sensors_come_and_go(env):
    dev = _device(env)
    env.meter.shows[3] = 21.5                                   # plugged in
    _run(dev, 1.0)
    assert _read(dev)[2] == (21.5, STATUS_OK)
    env.meter.shows[3] = None                                   # pulled out
    _run(dev, 1.0)
    assert _nan(_read(dev)[2], STATUS_NO_SENSOR)
    env.meter.shows[3] = BELOW
    _run(dev, 1.0)
    assert _nan(_read(dev)[2], STATUS_UNDERRANGE)
    assert _read(dev)[0] == (18.7, STATUS_OK)
    assert env.tags == []


def test_a_channel_that_is_no_longer_sent_goes_stale_alone(env):
    env.meter.shows[3] = 21.5
    dev = _device(env)
    env.meter.sends = (1, 2)                                    # as it might in Pt mode
    _run(dev, mod.STALE_S - 1.0)
    assert _read(dev)[2] == (21.5, STATUS_OK)                   # one lost message is no gap
    _run(dev, 1.5)
    got = _read(dev)
    assert got[0] == (18.7, STATUS_OK) and _nan(got[1], STATUS_NO_SENSOR)
    assert _nan(got[2], STATUS_FAILED) and _nan(got[3], STATUS_FAILED)
    assert "T3 not sent" in dev.check().summary
    assert env.tags == [] and dev._link_healthy() is True


def test_a_value_ages_while_nobody_polls(env):
    """A poll every 10 s must not show what the meter sent before it was switched off."""
    dev = _device(env)
    env.meter.on = False
    _run(dev, 10.0)
    assert all(_nan(p, STATUS_FAILED) for p in _read(dev))


def test_a_meter_switched_off_reads_nan_keeps_the_port_and_tags_once(env):
    dev = _device(env)
    _read(dev)
    env.meter.on = False
    _run(dev, 5.0)
    for _ in range(3):
        assert all(_nan(p, STATUS_FAILED) for p in _read(dev))
        _run(dev, 1.0)
    assert dev._link_healthy() is True and len(env.opened) == 1
    assert "switched off" in dev._last_error and not dev.check().ok
    assert [(t.label, t.severity) for t in env.tags] == [("SDL200 stopped sending data", "warn")]
    env.meter.on = True
    _run(dev, 1.0)
    assert _read(dev)[0] == (18.7, STATUS_OK) and dev._last_error is None
    assert env.tags[-1].label == "SDL200 sending data again" and len(env.tags) == 2
    assert all(t.origin_id == dev.data_id and t.immutable for t in env.tags)


def test_stray_bytes_of_a_switch_off_do_not_look_like_a_disturbed_port(env):
    dev = _device(env)
    env.serials[0].stream = playback([(0.5, b"\0\xf8")], env.clock())
    env.serials[0].ahead = next(env.serials[0].stream)
    _run(dev, mod.STALE_S + 0.2)
    _read(dev)
    assert dev._link_healthy() is True and "switched off" in dev._last_error


def _supervise(dev) -> None:
    dev.reconnect_backoff = 0.0                                 # BaseDevice._throttle: real clock
    dev._supervise()                                            # link down: ERROR, port freed
    assert dev.status == Status.ERROR and PORT not in PORTS_IN_USE
    dev._supervise()                                            # the port is there: reconnect


def test_a_port_reconfigured_by_another_program_is_opened_again(env):
    """Recorded on 2026-12-23: another program sets the port to a fast rate. The meter
    still sends, the port hands over zeros only, for as long as it stays open."""
    dev = _device(env)
    env.serials[0].wrong_speed = True
    _run(dev, mod.STALE_S + 1.0)
    assert all(_nan(p, STATUS_FAILED) for p in _read(dev))
    assert dev._link_healthy() is False and "changed the port's settings" in dev._last_error
    _supervise(dev)
    assert dev.status == Status.CONNECTED and len(env.opened) == 2
    assert _read(dev)[0] == (18.7, STATUS_OK)
    assert [t.label for t in env.tags] == ["SDL200 stopped sending data",
                                           "SDL200 sending data again"]


def test_an_unplugged_cable_drops_the_link_and_plugging_it_in_restores_it(env):
    dev = _device(env)
    env.serials[0].fail = OSError(errno.EIO, "Input/output error")
    _run(dev, 1.0)
    assert all(_nan(p, STATUS_FAILED) for p in _read(dev))
    assert dev._link_healthy() is False and "Input/output error" in dev._last_error
    assert PORT in PORTS_IN_USE                                 # still ours while it recovers
    infos, env.infos[:] = list(env.infos), []                   # the port is gone
    dev.reconnect_backoff = 0.0
    dev._supervise()
    dev._supervise()
    assert dev.status == Status.ERROR and len(env.opened) == 1  # no hammering
    env.infos[:] = infos
    dev._supervise()
    assert dev.status == Status.CONNECTED and _read(dev)[0] == (18.7, STATUS_OK)
    assert [t.severity for t in env.tags] == ["warn", "info"]


def test_check_reports_every_channel_and_lets_go_again(env):
    env.meter.shows = {1: 18.7, 2: None, 3: BELOW, 4: 1204.0}
    dev = _device(env, connect=False)
    result = dev.check()
    assert result.ok and result.sources == 4
    assert ("T1 18.7 °C, T2 no sensor or over range, T3 below range, T4 1204.0 °C"
            in result.summary)
    assert "no accuracy: set the sensor type" in result.summary
    assert PORT not in PORTS_IN_USE
    dev.connect()
    dev._drop_link("test")
    assert dev.check().ok and PORT in PORTS_IN_USE              # an active device stays connected
    dev.disconnect()
    env.meter.on = False
    result = dev.check()
    assert not result.ok and "switched off" in result.summary


# -- accuracy ---------------------------------------------------------------------------- #

@pytest.mark.parametrize("sensor,pct,floor", [
    ("K", 0.4, 0.5), ("J", 0.4, 0.5), ("T", 0.4, 0.5), ("E", 0.4, 0.5),
    ("R", 0.5, 3.0), ("S", 0.5, 3.0), ("Pt", 0.4, 1.0)])
def test_the_accuracy_is_the_manuals(sensor, pct, floor):
    assert sdl200_uncertainty(sensor) == Spec(
        systematic=FloorRel(floor / K_RECT, pct / 100 / K_RECT))


def test_no_accuracy_until_the_user_says_which_sensors(env):
    dev = _device(env, connect=False)
    assert all(s.uncertainty is None for s in dev.describe().sources)
    dev.set_option("sensor_type", "K")
    assert all(s.uncertainty == sdl200_uncertainty("K") for s in dev.describe().sources)
    assert dev.take_provenance_dirty() is True
    dev.set_option("sensor_type", "N")                          # not on this meter: ignored
    assert dev.describe().options[0].value == "K"
    dev.set_option("sensor_type", mod.SENSOR_UNKNOWN)
    assert all(s.uncertainty is None for s in dev.describe().sources)
    offered = {value for value, _ in dev.describe().options[0].choices}
    assert offered - {mod.SENSOR_UNKNOWN} == {"K", "J", "T", "E", "R", "S", "Pt"}


# -- the reader thread, through real pyserial on a pseudo-terminal, in real time ---------- #

@pytest.fixture
def pty_meter(monkeypatch):
    """A meter ten times as fast as the real one on a pseudo-terminal: ``shows`` (None:
    switched off) is sent until ``unplug()``; ``received()`` is all that was written to it."""
    pytest.importorskip("serial")
    if sys.platform == "win32":
        pytest.skip("a pseudo-terminal: POSIX only")
    import pty
    import tty
    monkeypatch.setattr(mod, "STALE_S", 0.6)
    monkeypatch.setattr(SDL200Device, "_cache", {})
    master, slave = pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    m = SimpleNamespace(port=os.ttyname(slave), meter=FakeMeter(), stop=threading.Event())
    written = bytearray()

    def send():
        for channel in itertools.cycle((1, 2, 3, 4)):
            if m.stop.wait(0.02):
                break
            if m.meter.on:
                os.write(master, m.meter.message(channel))
            try:
                written.extend(os.read(master, 100))
            except OSError:                                     # nothing was written to us
                pass
        os.close(master)
    thread = threading.Thread(target=send, daemon=True)

    def unplug():
        m.stop.set()
        thread.join(5)
    m.unplug, m.received = unplug, lambda: bytes(written)
    monkeypatch.setattr(mod, "discovery_ports", lambda: [] if m.stop.is_set() else
                        [SimpleNamespace(device=m.port, serial_number="", location=None)])
    thread.start()
    yield m
    unplug()
    os.close(slave)


def _until(cond, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def _readers() -> list:
    return [t for t in threading.enumerate() if t.name.startswith("fd-sdl200-")]


def test_the_whole_driver_on_a_real_port(pty_meter):
    (dev,) = SDL200Device.discover()
    readings: dict = {}
    dev.connect()
    dev.start(lambda r: readings.__setitem__(r.source, (r.value, r.status)))
    try:
        assert _until(lambda: readings.get("t1") == (18.7, STATUS_OK))
        assert _until(lambda: "t2" in readings and _nan(readings["t2"], STATUS_NO_SENSOR))
        assert len(_readers()) == 1
        pty_meter.meter.shows[1] = 25.0
        assert _until(lambda: readings["t1"] == (25.0, STATUS_OK))
        pty_meter.meter.on = False
        assert _until(lambda: _nan(readings["t1"], STATUS_FAILED))
        pty_meter.meter.on = True
        assert _until(lambda: readings["t1"] == (25.0, STATUS_OK))
        pty_meter.unplug()
        assert _until(lambda: dev.status == Status.ERROR)
        assert _nan(readings["t1"], STATUS_FAILED)
    finally:
        dev.disconnect()
    assert _readers() == [] and pty_meter.port not in PORTS_IN_USE
    assert pty_meter.received() == b""                          # not one byte went out


def test_disconnect_ends_the_reader_before_the_port_closes(pty_meter):
    dev = SDL200Device(MeterInfo(pty_meter.port))
    for _ in range(3):
        dev.connect()
        ser = dev._meter.ser
        dev.disconnect()
        assert _readers() == [] and not ser.is_open


def test_a_failed_connect_leaves_no_thread_behind(pty_meter, monkeypatch):
    monkeypatch.setattr(mod, "CONNECT_TIMEOUT_S", 0.2)
    pty_meter.meter.on = False
    dev = SDL200Device(MeterInfo(pty_meter.port))
    time.sleep(0.1)
    with pytest.raises(NoData):
        dev.connect()
    assert _readers() == [] and pty_meter.port not in PORTS_IN_USE
