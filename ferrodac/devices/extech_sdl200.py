"""Extech SDL200 four-channel thermometer on its PC interface (RS232/USB cable).

The meter's own manual does not describe the interface. What is used here was MEASURED
on a real SDL200 on 2026-12-23, or comes from the documents of its makers (Extech's
"SW Protocol (All Versions)", Version 2; the manual of the Lutron TM-947SD, which is
the same meter under its maker's name). docs/extech-sdl200-driver.md grades every fact;
the ones not seen on a real meter are marked NOT SEEN below, each where it is defined.

    9600 baud, 8 data bits, 1 stop bit, no parity, no handshake.
    The meter SENDS by itself: one 16-byte message per channel, channels 1, 2, 3, 4 in
    turn, all four every 0.94 s, also for a channel without a sensor:

      byte 0      02 (hex)            start
      byte 1      '4'                 message format, version 2
      byte 2      '1'-'4'             channel T1-T4
      bytes 3-4   '01' °C, '02' °F    the unit the meter displays
      byte 5      '0' plus, '1' minus
      byte 6      '0' or '1'          number of decimals
      bytes 7-14  eight digits        the displayed number, or '0000' and four times
                                      18 (hex) when the meter has no number to show
      byte 15     0D (hex)            end

There is no checksum, no serial number, no request and no sign of HOLD, MAX, MIN or
T1-T2 in a message. The cable has no line towards the meter: this driver never writes
to a port. Temperatures are always reported in °C, whatever the meter displays.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from ..core.base import BaseDevice
from ..core.identity import usb_serial_is_own
from ..core.device import (
    CheckResult,
    Device,
    Interface,
    Option,
    RateControl,
    RateMode,
    Source,
)
from ..core.reading import STATUS_FAILED, STATUS_NO_SENSOR, STATUS_OK, STATUS_UNDERRANGE
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import port_busy, posix_exclusive_kwargs
from ..core.tag import ORIGIN_DEVICE, Marker, color_for
from .uncertainty_specs import sdl200_uncertainty

try:
    import serial
    HAVE_SERIAL = True
except ImportError:  # pragma: no cover
    serial = None
    HAVE_SERIAL = False

log = logging.getLogger("ferrodac.extech_sdl200")

# --- protocol constants --------------------------------------------------------------- #
# Measured on the real meter unless marked NOT SEEN (then: from the documents only).
BAUD = 9600
MESSAGE_LEN = 16
STX, CR = 0x02, 0x0D
VERSION = ord("4")
CHANNELS = (1, 2, 3, 4)          # NOT SEEN that digit n is input Tn: TM-947SD p. 21 (the
#                                  one sensor of the recordings came as 1)
# The same message for more channels: a Lutron BTM-4208SD sends 1-9, A, B, C (its manual
# p. 23). One of these says that the instrument is not an SDL200.
OTHER_CHANNELS = {byte: int(chr(byte), 16) for byte in b"56789ABC"}
UNIT_C, UNIT_F = "°C", "°F"
UNITS = {b"01": UNIT_C,
         b"02": UNIT_F}          # NOT SEEN: Extech protocol sheet p. 3, TM-947SD p. 21
SIGNS = {ord("0"): 1,
         ord("1"): -1}           # NOT SEEN: Extech protocol sheet p. 3, TM-947SD p. 21
DECIMALS = {ord("1"): 1,
            ord("0"): 0}         # NOT SEEN: from 1000 degrees up the meter shows whole
#                                  degrees (manual p. 10). The sheet's 2 and 3 decimals
#                                  do not exist on this meter: such a message is dropped.
NO_NUMBER_PREFIX = b"0000"
# Four 18 (hex) is what a channel WITHOUT a sensor sends (measured). The protocol sheet
# names the same field (an arrow up, 18 hex in the old PC character set) for "over
# range", and the meter's display shows dashes for both, so the two cannot be told apart.
NO_SENSOR_BYTE = 0x18
# NOT SEEN, and the byte itself is a GUESS: the sheet prints an arrow down for "under
# range"; 19 hex is that arrow in the character set in which 18 hex is the arrow up.
UNDERRANGE_BYTE = 0x19
# The widest span the meter can display: Pt100 down to -199.9 °C, type R up to 1700 °C
# (manual pp. 10-11). A number outside it is a damaged message, not a temperature.
MIN_C, MAX_C = -200.0, 1700.0
NO_SENSOR, UNDER_RANGE = "no sensor or over range", "below range"     # Message.gap

# --- timing --------------------------------------------------------------------------- #
ROUND_S = 0.94                   # every channel once (measured: 0.88-1.00 s)
PORT_TIMEOUT_S = 0.05            # one blocking read
MESSAGE_SPAN_S = 0.1             # 16 bytes take 17 ms, the next message starts 0.16 s
#                                  or more after this one: bytes further apart than this
#                                  never belong to one message
STALE_S = 3.0                    # a value this old is gone (three rounds missed)
FIRST_BYTES_S = 0.6              # the longest pause between messages is 0.43 s
PROBE_LISTEN_S = 1.8             # a first message that was cut, the pause after it, one
#                                  whole round and the message that begins the next
FOREIGN_BYTES = 48               # this much traffic without one message: not this meter
CONNECT_TIMEOUT_S = 2.0
PROBE_RETRY_S = 30.0             # listen again on a silent port (a meter switched on later)


class NoData(Exception):
    """No valid message arrived in time: the meter is off, unplugged or another one."""


# --------------------------------------------------------------------------- #
#  Messages
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Message:
    """One decoded message: what the meter displays for one channel."""
    channel: int
    unit: str
    value: Optional[float]       # in ``unit``; None when the meter has no number…
    gap: str = ""                # …and why: NO_SENSOR or UNDER_RANGE

    @property
    def celsius(self) -> float:
        if self.value is None:
            return math.nan
        return to_celsius(self.value, self.unit)


def to_celsius(value: float, unit: str) -> float:
    return (value - 32.0) * 5.0 / 9.0 if unit == UNIT_F else value


def decode_message(raw: bytes) -> Optional[Message]:
    """The message in ``raw``, or None unless every one of its 16 bytes is one this
    meter can send. There is no checksum, so nothing is ever guessed or repaired."""
    if (len(raw) != MESSAGE_LEN or raw[0] != STX or raw[15] != CR or raw[1] != VERSION
            or not ord("1") <= raw[2] <= ord("4")):
        return None
    unit, sign, decimals = UNITS.get(bytes(raw[3:5])), SIGNS.get(raw[5]), DECIMALS.get(raw[6])
    if unit is None or sign is None or decimals is None:
        return None
    channel, digits = raw[2] - ord("0"), bytes(raw[7:15])
    if digits == NO_NUMBER_PREFIX + bytes([NO_SENSOR_BYTE]) * 4:
        return Message(channel, unit, None, NO_SENSOR)
    if digits == NO_NUMBER_PREFIX + bytes([UNDERRANGE_BYTE]) * 4:
        return Message(channel, unit, None, UNDER_RANGE)
    if not digits.isdigit():                         # bytes.isdigit: ASCII '0'-'9' only
        return None
    value = sign * int(digits) / 10 ** decimals
    if not MIN_C <= to_celsius(value, unit) <= MAX_C:
        return None
    return Message(channel, unit, value)


class Assembler:
    """Cuts the byte stream into messages.

    A message starts at every 02 (which occurs nowhere else in one), so a message that
    was cut off never swallows the next. Its 16 bytes must arrive within
    ``MESSAGE_SPAN_S``: the head of one message and the tail of a later one can add up
    to 16 perfectly formed bytes (another channel's number), and only the pause between
    them tells."""

    def __init__(self):
        self._buf = bytearray()
        self._t0 = 0.0
        self.noise = 0                       # bytes that were not part of a message
        self.heads = 0                       # beginnings of one: 02, '4', channel
        self.others: set[int] = set()        # the channels above 4 among them

    def feed(self, data: bytes, now: float) -> list[Message]:
        """The messages completed by ``data``, which arrived at ``now`` (seconds)."""
        found = []
        if self._buf and now - self._t0 > MESSAGE_SPAN_S:
            self._drop()
        for byte in data:
            if byte == STX:
                self._drop()
                self._buf.append(byte)
                self._t0 = now
                continue
            if not self._buf:
                self.noise += byte != 0      # a 00 is a line held low, not somebody's data
                continue
            self._buf.append(byte)
            if len(self._buf) == 3 and self._buf[1] == VERSION:
                if byte in OTHER_CHANNELS:
                    self.others.add(OTHER_CHANNELS[byte])
                    self.heads += 1
                elif byte in b"1234":
                    self.heads += 1
            if byte == CR or len(self._buf) == MESSAGE_LEN:
                message = decode_message(bytes(self._buf))
                if message is None:
                    self._drop()
                else:
                    found.append(message)
                    self._buf.clear()
        return found

    def _drop(self) -> None:
        self.noise += len(self._buf)
        self._buf.clear()


# --------------------------------------------------------------------------- #
#  Controller (no ferroDAC / Qt dependencies)
# --------------------------------------------------------------------------- #
class SDL200:
    """One SDL200 on an open serial port. ``pump()`` takes in what the port delivers;
    ``start()`` does that on a thread, so the bytes are timed as they arrive (see
    ``Assembler``) and the age of every value is known however rarely it is asked for.
    Nothing here writes to the port."""

    def __init__(self, ser):
        self.ser = ser
        self.assembler = Assembler()
        self.error: Optional[Exception] = None       # the port failed: reading has ended
        self._heard: dict[int, tuple[Message, float]] = {}     # channel -> (message, when)
        self._bytes_at = -math.inf                   # when the last byte came in
        self._unused = 0                             # bytes since the last message
        self._news = threading.Condition()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- taking in the stream ------------------------------------------------------------
    def pump(self) -> list[Message]:
        """One read of the port (at most ``PORT_TIMEOUT_S``) and the messages it
        completed. Serial errors propagate."""
        data = self.ser.read(max(1, self.ser.in_waiting))
        now = time.monotonic()
        messages = self.assembler.feed(data, now)
        with self._news:
            if data:
                self._bytes_at = now
                self._unused += len(data)
            for message in messages:
                self._heard[message.channel] = (message, now)
            if messages:
                self._unused = 0
                self._news.notify_all()
        return messages

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"fd-sdl200-{getattr(self.ser, 'port', '')}")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.pump()
            except Exception as exc:  # noqa: BLE001  # silent-ok: kept in .error; the device drops the link and logs it
                with self._news:
                    self.error = exc
                    self._news.notify_all()
                return

    def close(self) -> None:
        """Stop the thread, then close the port (never while a read is inside it, which
        Windows does not define)."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        _close(self.ser)

    # -- what was heard --------------------------------------------------------------------
    def latest(self, channel: int) -> Optional[Message]:
        """The channel's newest message, or None when none came for ``STALE_S``."""
        message, at = self._heard.get(channel, (None, -math.inf))
        return message if time.monotonic() - at <= STALE_S else None

    def channels(self) -> set[int]:
        """The channels heard within ``STALE_S``."""
        return {c for c in CHANNELS if self.latest(c) is not None}

    def garbled(self) -> bool:
        """Bytes keep coming, but none of them has made a message for ``STALE_S``. Seen
        on 2026-12-23, when another program had set the port to a much faster rate: every
        message arrived as 37-41 zero bytes until the port was opened again. (The one or
        two stray bytes of an open or a switch-off do not count.)"""
        return (not self.channels() and self._unused >= FOREIGN_BYTES
                and time.monotonic() - self._bytes_at <= STALE_S)

    def wait_round(self, timeout: float) -> set[int]:
        """Wait until all four channels were heard, the port failed (raised) or the
        time is up; the channels heard."""
        with self._news:
            self._news.wait_for(lambda: self.error is not None
                                or len(self._heard) == len(CHANNELS), timeout)
            if self.error is not None:
                raise self.error
            return set(self._heard)


def _close(ser) -> None:
    try:
        ser.close()
    except OSError as exc:              # pyserial's SerialException is an OSError
        log.debug("closing a port that is already gone: %s", exc)


def _open_serial(port: str):
    if serial is None:
        raise RuntimeError("pyserial not available")
    # DTR stays on (pyserial's default): in the maker's cable drawing (TM-947SD p. 21)
    # that pin feeds the meter's output. Not tried without.
    return serial.Serial(port, BAUD, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
                         stopbits=serial.STOPBITS_ONE, timeout=PORT_TIMEOUT_S,
                         **posix_exclusive_kwargs())


# --------------------------------------------------------------------------- #
#  Discovery
# --------------------------------------------------------------------------- #
@dataclass
class MeterInfo:
    port: str
    usb_serial: str = ""
    usb_interface: str = ""


@dataclass
class Verdict:
    kind: str                          # meter | unsure | foreign | silent | unavailable
    info: Optional[MeterInfo] = None
    channels: tuple = ()               # the channel numbers heard (unsure)
    retry_at: float = field(default=math.inf)


def listen(port: str) -> Verdict:
    """Open ``port``, listen for the meter without sending anything, close it. A silent
    port costs ``FIRST_BYTES_S``, one with other traffic less, the meter one round and
    the message after it.

    ``meter``: temperature messages from all four channels and then the round beginning
    again, so there is no fifth. ``unsure``: messages in this format, but from fewer or
    more channels (another Extech or Lutron thermometer, or a stream someone else
    disturbs): listened to again later. ``foreign``: other traffic, never listened to
    again while the port stays plugged in. ``silent``: nothing, retried later (a meter
    that is off). ``unavailable``: the port would not open, retried later. A port that is
    busy raises: no verdict (serial_arbiter)."""
    try:
        ser = _open_serial(port)
    except Exception as exc:  # noqa: BLE001 — a port that will not open is not ours now…
        if port_busy(exc):
            raise                       # …unless somebody holds it: no verdict yet
        return Verdict("unavailable")
    heard: set[int] = set()
    again = False                       # a message after all four: the round is complete
    try:
        meter = SDL200(ser)
        others = meter.assembler.others
        start = time.monotonic()
        while not again and not others:
            for message in meter.pump():
                again = again or len(heard) == len(CHANNELS)
                heard.add(message.channel)
            elapsed = time.monotonic() - start
            if elapsed >= (PROBE_LISTEN_S if heard else FIRST_BYTES_S):
                break
            if not heard and meter.assembler.noise >= FOREIGN_BYTES:
                break
    except Exception:  # noqa: BLE001  # silent-ok: a port error mid-listen means no meter answers here now
        return Verdict("unavailable")
    finally:
        _close(ser)
    if again and not others:
        return Verdict("meter", MeterInfo(port))
    if heard or meter.assembler.heads:
        return Verdict("unsure", channels=tuple(sorted(heard | others)))
    return Verdict("foreign" if meter.assembler.noise >= MESSAGE_LEN else "silent")


def _usb_interface(location) -> str:
    """The USB interface number in a pyserial port location ('1-1.2:1.1' -> '1')."""
    if not location or ":" not in location:
        return ""
    return location.rsplit(":", 1)[1].split(".")[-1]


def hardware_ident(info: MeterInfo) -> str:
    """The meter sends no serial number, so its identity is the USB cable's (plus
    ':if<n>' for a non-zero interface of a multi-port adapter), else the port."""
    if not info.usb_serial:
        return info.port
    if info.usb_interface in ("", "0"):
        return info.usb_serial
    return f"{info.usb_serial}:if{info.usb_interface}"


# --------------------------------------------------------------------------- #
#  Device
# --------------------------------------------------------------------------- #
SENSOR_UNKNOWN = "unknown"
SENSOR_CHOICES = (
    (SENSOR_UNKNOWN, "Not set (no accuracy shown)"),
    ("K", "Type K"), ("J", "Type J"), ("T", "Type T"), ("E", "Type E"),
    ("R", "Type R"), ("S", "Type S"), ("Pt", "Pt100"),
)

GAP_STATUS = {NO_SENSOR: STATUS_NO_SENSOR, UNDER_RANGE: STATUS_UNDERRANGE}

SILENT = ("no data from the meter: switched off (it does so by itself after 10 min "
          "unless PoFF is OFF), battery empty, or cable unplugged")
GARBLED = ("the port delivers bytes but no message of the meter: another program may "
           "have changed the port's settings")


class SDL200Device(BaseDevice):
    """An Extech SDL200: the temperatures of T1-T4 in °C, and a tag when the meter stops
    sending or sends again. It has no controls: nothing can be sent to the meter."""

    driver = "extech_sdl200"
    discoverable = True
    reconnectable = True            # a serial link: the supervisor reopens it

    _cache: dict = {}               # port -> Verdict
    _active_ports = PORTS_IN_USE    # shared across all serial drivers (arbiter)
    _cls_lock = SERIAL_LOCK

    def __init__(self, info: MeterInfo):
        self._info = info
        self._port = info.port
        super().__init__(
            instance_id=f"sdl200:{info.port}",
            name="Extech SDL200",
            interface=Interface(kind="rs232", params={"port": info.port, "baud": BAUD}),
            sources=[Source(id=f"t{c}", name=f"T{c}", unit=UNIT_C) for c in CHANNELS],
            options=[Option("sensor_type", "Sensor type set on the meter (tYPE)",
                            choices=SENSOR_CHOICES, value=SENSOR_UNKNOWN)],
            # not faster than the meter's own round, or one message would be stored as
            # two measurements
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=1.0 / ROUND_S,
                             default_hz=1.0, min_hz=0.1, max_hz=1.0),
            primary_source="t1",
            hardware_id=f"SDL200:{hardware_ident(info)}",
            port_identity=not usb_serial_is_own(info.usb_serial),
            model="SDL200",
            manufacturer="Extech",
        )
        self._meter: Optional[SDL200] = None
        self._port_claim = PortClaim(info.port)   # held while connected (arbiter contract)
        self._lost: Optional[str] = None          # why there is no data (tagged); kept
        #                                           across a reconnect, so its end is tagged

    # -- discovery ---------------------------------------------------------------------
    @classmethod
    def discover(cls) -> list[Device]:
        if not HAVE_SERIAL:
            return []
        ports = {p.device: p for p in discovery_ports()}
        now = time.monotonic()
        with cls._cls_lock:
            for port in [p for p in cls._cache if p not in ports]:
                del cls._cache[port]                      # unplugged: forget the verdict
            due = [p for p in ports if p not in cls._active_ports
                   and (p not in cls._cache or now >= cls._cache[p].retry_at)]
        for port in due:
            # slow work outside the lock, under a claim re-checked at this moment: a
            # device that took the port meanwhile, or a probe of another driver, wins
            # sure: only this meter sends its four channels, no fifth, in this format, and
            # with no line towards it no other driver could learn more
            ran, verdict = probe_claimed(port, listen, who="extech_sdl200",
                                         sure=lambda v: v.info is not None)
            if not ran or verdict is None:
                continue
            if verdict.info is not None:
                pinfo = ports[port]
                verdict.info.usb_serial = getattr(pinfo, "serial_number", None) or ""
                verdict.info.usb_interface = _usb_interface(getattr(pinfo, "location", None))
                log.info("extech_sdl200: SDL200 at %s", port)
            elif verdict.kind != "foreign":
                verdict.retry_at = time.monotonic() + PROBE_RETRY_S
            with cls._cls_lock:
                was = cls._cache.get(port)
                if port not in cls._active_ports:
                    cls._cache[port] = verdict
            if verdict.kind == "unsure" and (was is None or was.kind != "unsure"):
                log.info("extech_sdl200: %s sends this message format, for channels %s; "
                         "an SDL200 sends 1-4, over and over. Not offered, tried again "
                         "every %g s", port, list(verdict.channels), PROBE_RETRY_S)
        with cls._cls_lock:
            infos = [v.info for p, v in cls._cache.items()
                     if v.info is not None and p not in cls._active_ports]
        return [cls(info) for info in infos]

    # -- lifecycle ---------------------------------------------------------------------
    def _connect(self) -> None:
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial not available")
        self._drop_link(None)                             # reconnect without a leak
        # claim before opening (waits for a discovery probe in flight); kept while
        # connected, released if the connect fails
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        meter = None
        try:
            meter = SDL200(_open_serial(self._port))
            meter.start()
            if not meter.wait_round(CONNECT_TIMEOUT_S):
                raise NoData(GARBLED if meter.garbled() else SILENT)
        except BaseException:
            if meter is not None:
                meter.close()
            self._port_claim.release()
            raise
        self._meter = meter
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)       # we hold it now

    def _disconnect(self) -> None:
        self._drop_link(None)
        self._port_claim.release()

    def _drop_link(self, msg: Optional[str]) -> None:
        if msg is not None:
            self._last_error = msg
            log.warning("%s: link dropped: %s", self._instance_id, msg)
        meter, self._meter = self._meter, None
        if meter is not None:
            meter.close()

    def _link_healthy(self) -> Optional[bool]:
        return self._meter is not None

    def _port_present(self) -> bool:
        try:
            return self._port in {p.device for p in discovery_ports()}
        except Exception:  # noqa: BLE001  # silent-ok: an enumeration hiccup must not stall the reconnect; assume present
            return True

    def check(self) -> CheckResult:
        """Report the live meter, or connect once to read it (then let go, unless the
        device is active and only its link had dropped: then it stays connected)."""
        n = len(self._sources)
        with self._guard():
            if self._meter is not None:
                if not self._meter.channels():
                    return CheckResult(False, GARBLED if self._meter.garbled() else SILENT, n)
                return CheckResult(True, self._summary(self._meter), n)
            active = self._port_claim.held
            try:
                self._connect()
            except Exception as exc:  # noqa: BLE001  # silent-ok: the failure IS the result, shown in the config GUI
                return CheckResult(False, f"Connection failed: {exc}")
            try:
                assert self._meter is not None
                return CheckResult(True, self._summary(self._meter), n)
            finally:
                if not active:
                    self._disconnect()

    def _summary(self, meter: SDL200) -> str:
        """'SDL200 sends data · T1 18.7 °C, T2-T4 …' with what is missing named."""
        parts, unit = [], ""
        for c in CHANNELS:
            m = meter.latest(c)
            if m is None:
                parts.append(f"T{c} not sent")
            elif m.value is None:
                parts.append(f"T{c} {m.gap}")
            else:
                parts.append(f"T{c} {m.celsius:.1f} °C")
                unit = m.unit
        text = "SDL200 sends data · " + ", ".join(parts)
        if unit == UNIT_F:
            text += " · the meter displays °F"
        if self._option_values.get("sensor_type") == SENSOR_UNKNOWN:
            text += " · no accuracy: set the sensor type"
        return text

    # -- configuration -----------------------------------------------------------------
    def _on_option(self, key: str, value) -> None:
        """The meter never says which sensor type it is set to, and its accuracy depends
        on it, so the user says it here."""
        if key == "sensor_type":
            for source in self._sources:
                self.set_uncertainty(source.id, sdl200_uncertainty(value))

    # -- data plane --------------------------------------------------------------------
    def _read(self, source: Source):
        meter = self._watch()
        message = meter.latest(int(source.id[1:])) if meter is not None else None
        if message is None:
            return math.nan, STATUS_FAILED
        return message.celsius, GAP_STATUS.get(message.gap, STATUS_OK)

    def _watch(self) -> Optional[SDL200]:
        """The meter if its link is up, after noting whether it stopped or resumed
        sending. A silent meter keeps the port (it may only be switched off); a failed
        port and a stream without messages drop the link, and the supervisor opens the
        port again, which also puts its settings right."""
        meter = self._meter
        if meter is None:
            return None
        if meter.error is not None:
            reason = f"{type(meter.error).__name__}: {meter.error}"
        elif meter.channels():
            if self._lost is not None:
                if self._last_error == self._lost:
                    self._last_error = None
                self._lost = None
                self._tag("info", "SDL200 sending data again", {})
            return meter
        elif not meter.garbled():
            self._lose(SILENT)
            self._last_error = SILENT
            return meter
        else:
            reason = GARBLED
        self._lose(reason)
        self._drop_link(reason)
        return None

    def _lose(self, reason: str) -> None:
        if self._lost is None:
            self._tag("warn", "SDL200 stopped sending data", {"reason": reason})
        self._lost = reason

    def _tag(self, severity: str, label: str, payload: dict) -> None:
        kind = "meter-state"
        self.emit_tag(Marker(
            id=uuid.uuid4().hex,
            t=time.time(),
            kind=kind,
            label=label,
            color=color_for(kind, severity),
            origin_kind=ORIGIN_DEVICE,
            origin_id=self.data_id,
            scope=f"device:{self.data_id}",
            severity=severity,
            payload=payload,
            immutable=True,
        ))


__all__ = ["Assembler", "Message", "SDL200", "SDL200Device", "decode_message", "listen"]
