"""INFICON BPG400 Bayard-Alpert / Pirani vacuum gauge on its RS232C line.

Protocol per the INFICON operating manual tina03e1-b (2004-02), §4.6 "RS232C
Interface", reimplemented from its description (docs/inficon-bpg400-driver.md):

    9600 baud, 8 data bits, 1 stop bit, no parity, no handshake.
    The gauge SENDS a nine-byte frame about every 20 ms without being asked:

      byte 0  length of the data string   7
      byte 1  page number                 5
      byte 2  status                      bits 0-1 emission (off / 25 µA / 5 mA / degas),
                                          bit 2 1000 mbar adjustment, bit 3 toggle,
                                          bits 4-5 display unit (mbar / Torr / Pa)
      byte 3  error                       high nibble: 5 Pirani adjusted poorly,
                                          8 BA error, 9 Pirani error
      byte 4  measurement high byte       p = 10 ** ((hi * 256 + lo) / 4000 - c),
      byte 5  measurement low byte        c = 12.5 mbar / 12.625 Torr / 10.5 Pa
      byte 6  software version            version = value / 20
      byte 7  sensor type                 10 = BPG400
      byte 8  checksum                    low byte of the sum of bytes 1..7

    Commands go the other way as five bytes: 3, three data bytes, the low byte of
    their sum. The manual defines six (``COMMANDS``); the toggle bit of the status
    byte flips for every command the gauge received correctly.

Discovery and the poll only LISTEN: nothing is sent to a port unless a control is
written, and then only one of the manual's six commands. Pressure is always reported
in mbar, whatever unit the gauge displays.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from ..core.base import BaseDevice
from ..core.device import (
    CheckResult,
    Device,
    Interface,
    Modality,
    Param,
    RateControl,
    RateMode,
    Sink,
    SinkKind,
    Source,
)
from ..core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK, discovery_ports
from ..core.serial_connect import posix_exclusive_kwargs
from ..core.tag import ORIGIN_DEVICE, Marker, color_for
from .uncertainty_specs import gauge_uncertainty

try:
    import serial
    HAVE_SERIAL = True
except ImportError:  # pragma: no cover
    serial = None
    HAVE_SERIAL = False

log = logging.getLogger("ferrodac.inficon_bpg400")

# --- protocol constants (manual §4.6) ------------------------------------------------ #
BAUD = 9600
FRAME_LEN = 9
DATA_LEN = 7                     # byte 0 of every output frame
PAGE = 5                         # byte 1 of every output frame
CMD_LEN = 3                      # byte 0 of every command
SENSOR_TYPES = {10: "BPG400"}    # byte 7; other values are not this driver's gauge

UNITS = ("mbar", "Torr", "Pa")   # status bits 4-5 = 0 / 1 / 2 (3 is undefined)
_UNIT_OFFSET = (12.5, 12.625, 10.5)
_TO_MBAR = (1.0, 1013.25 / 760.0, 0.01)

EMISSION_OFF, EMISSION_25UA, EMISSION_5MA, EMISSION_DEGAS = range(4)
EMISSION_TEXT = ("off", "25 µA", "5 mA", "degas")
TOGGLE_BIT = 0x08
ADJUST_BIT = 0x04

ERR_PIRANI_ADJUST, ERR_BA, ERR_PIRANI = 5, 8, 9      # high nibble of the error byte
ERROR_TEXT = {ERR_PIRANI_ADJUST: "Pirani adjusted poorly", ERR_BA: "BA (hot cathode) error",
              ERR_PIRANI: "Pirani error"}
SENSOR_ERRORS = (ERR_BA, ERR_PIRANI)                  # the pressure is not valid

# The six input strings of the manual's table (data bytes 1..3; byte 0 and the
# checksum are added by command_frame). Nothing else is ever sent.
COMMANDS = {
    "unit_mbar": (16, 62, 0),
    "unit_torr": (16, 62, 1),
    "unit_pa": (16, 62, 2),
    "store_unit": (32, 62, 62),      # power-failure-safe storage of the current unit
    "degas_on": (16, 93, 148),       # the gauge ends degas by itself after 3 min
    "degas_off": (16, 93, 105),
}
_UNIT_COMMAND = {"mbar": "unit_mbar", "Torr": "unit_torr", "Pa": "unit_pa"}
DEGAS_MAX_MBAR = 7.2e-6          # manual §4.4: degas below this, at 5 mA emission

# --- timing --------------------------------------------------------------------------- #
PORT_TIMEOUT_S = 0.05            # one blocking read; a frame is 9.4 ms on the wire
PROBE_LISTEN_S = 0.3             # ~15 frame periods to see the two a probe requires
PROBE_FRAMES = 2
READ_TIMEOUT_S = 0.25            # a fresh frame normally arrives within 40 ms
CONNECT_TIMEOUT_S = 1.0
ACK_TIMEOUT_S = 0.5              # toggle bit flipped after a command
CONFIRM_TIMEOUT_S = 2.0          # the commanded state shows in the frames
COMMAND_ATTEMPTS = 2             # every command is idempotent, so one resend is safe
PROBE_RETRY_S = 30.0             # listen again on a silent port (a gauge powered later)
CLAIM_WAIT_S = 3.0               # a discovery probe may hold the port briefly


class NoFrame(Exception):
    """No valid frame arrived in time: the gauge is unpowered, unplugged or not a BPG400."""


class CommandError(Exception):
    """The gauge did not take a command (no acknowledgement or the state did not follow)."""


# --------------------------------------------------------------------------- #
#  Frames
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Frame:
    """One decoded output frame."""
    status: int
    error: int
    measurement: int
    version: int
    sensor_type: int

    @property
    def emission(self) -> int:
        return self.status & 0x03

    @property
    def adjusting(self) -> bool:
        return bool(self.status & ADJUST_BIT)

    @property
    def toggle(self) -> bool:
        return bool(self.status & TOGGLE_BIT)

    @property
    def unit_index(self) -> int:
        return (self.status >> 4) & 0x03

    @property
    def unit(self) -> Optional[str]:
        i = self.unit_index
        return UNITS[i] if i < len(UNITS) else None

    @property
    def error_code(self) -> int:
        return self.error >> 4

    @property
    def sensor_error(self) -> bool:
        return self.error_code in SENSOR_ERRORS

    @property
    def firmware(self) -> str:
        return format_version(self.version)

    def pressure(self) -> float:
        """The pressure in the gauge's display unit (manual rule for that unit); NaN
        when the unit bits hold the undefined value 3."""
        i = self.unit_index
        if i >= len(UNITS):
            return math.nan
        return 10.0 ** (self.measurement / 4000.0 - _UNIT_OFFSET[i])

    def pressure_mbar(self) -> float:
        i = self.unit_index
        if i >= len(UNITS):
            return math.nan
        return self.pressure() * _TO_MBAR[i]


def format_version(value: int) -> str:
    """Software version = byte 6 / 20 (manual: 20 -> 1.0, 32 -> 1.6)."""
    text = f"{value / 20:.2f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def checksum(data) -> int:
    return sum(data) & 0xFF


def decode_frame(raw: bytes) -> Optional[Frame]:
    """The frame in ``raw`` (nine bytes), or None if it is not a valid one."""
    if len(raw) != FRAME_LEN or raw[0] != DATA_LEN or raw[1] != PAGE:
        return None
    if checksum(raw[1:8]) != raw[8]:
        return None
    return Frame(status=raw[2], error=raw[3], measurement=raw[4] << 8 | raw[5],
                 version=raw[6], sensor_type=raw[7])


def scan(buf: bytes) -> tuple[list[Frame], int]:
    """Every valid frame in ``buf`` and how many bytes were consumed; the rest (fewer
    than nine bytes) may be the head of the next frame. Resynchronises byte by byte on
    the manual's three checks: length 7, page 5, checksum."""
    frames: list[Frame] = []
    i = 0
    while i + FRAME_LEN <= len(buf):
        frame = decode_frame(bytes(buf[i:i + FRAME_LEN]))
        if frame is None:
            i += 1
            continue
        frames.append(frame)
        i += FRAME_LEN
    return frames, i


def command_frame(name: str) -> bytes:
    """The five bytes of one of the manual's commands (KeyError for anything else)."""
    data = COMMANDS[name]
    return bytes((CMD_LEN, *data, checksum(data)))


# --------------------------------------------------------------------------- #
#  Controller (no ferroDAC / Qt dependencies)
# --------------------------------------------------------------------------- #
class BPG400:
    """One BPG400 on an open serial port: the newest frame on demand, and commands."""

    def __init__(self, ser, sensor_type: Optional[int] = None):
        self.ser = ser
        self.sensor_type = sensor_type        # frames of another type are ignored
        self.received = 0                     # bytes the last collect() read

    def collect(self, count: int, timeout: float) -> list[Frame]:
        """Drop what is buffered, then return up to ``count`` frames that arrive within
        ``timeout`` (fewer if the time runs out). Serial errors propagate."""
        ser = self.ser
        ser.reset_input_buffer()
        self.received = 0
        buf = b""
        found: list[Frame] = []
        deadline = time.monotonic() + timeout
        while True:
            chunk = ser.read(max(FRAME_LEN, ser.in_waiting))
            if chunk:
                self.received += len(chunk)
                frames, used = scan(buf + chunk)
                buf = (buf + chunk)[used:]
                found += [f for f in frames
                          if self.sensor_type is None or f.sensor_type == self.sensor_type]
                if len(found) >= count:
                    return found[:count]
            if time.monotonic() >= deadline:
                return found

    def latest(self, timeout: float = READ_TIMEOUT_S) -> Frame:
        frames = self.collect(1, timeout)
        if not frames:
            raise NoFrame(f"no BPG400 frame within {timeout:g} s")
        return frames[0]

    def wait_for(self, done, timeout: float) -> Frame:
        """The first fresh frame for which ``done(frame)`` holds; CommandError if none
        does within ``timeout``, NoFrame if the gauge goes silent."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandError(f"state not reached within {timeout:g} s")
            frame = self.latest(min(READ_TIMEOUT_S, max(remaining, 0.05)))
            if done(frame):
                return frame

    def command(self, name: str) -> Frame:
        """Send one of the manual's commands and wait for the toggle bit to flip (the
        gauge's acknowledgement). Resent once; CommandError if never acknowledged."""
        raw = command_frame(name)
        for _ in range(COMMAND_ATTEMPTS):
            before = self.latest().toggle
            self.ser.write(raw)
            self.ser.flush()
            try:
                return self.wait_for(lambda f, was=before: f.toggle != was, ACK_TIMEOUT_S)
            except CommandError:
                continue
        raise CommandError(f"the gauge did not acknowledge {name}")

    def close(self) -> None:
        _close(self.ser)


def _close(ser) -> None:
    try:
        ser.close()
    except OSError as exc:              # pyserial's SerialException is an OSError
        log.debug("closing a port that is already gone: %s", exc)


def _open_serial(port: str):
    if serial is None:
        raise RuntimeError("pyserial not available")
    return serial.Serial(port, BAUD, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
                         stopbits=serial.STOPBITS_ONE, timeout=PORT_TIMEOUT_S,
                         write_timeout=0.5, **posix_exclusive_kwargs())


# --------------------------------------------------------------------------- #
#  Discovery
# --------------------------------------------------------------------------- #
@dataclass
class GaugeInfo:
    port: str
    sensor_type: int
    firmware: str
    unit: str
    usb_serial: str = ""
    usb_interface: str = ""


@dataclass
class Verdict:
    kind: str                          # gauge | foreign | silent | unavailable
    info: Optional[GaugeInfo] = None
    retry_at: float = field(default=math.inf)


def listen(port: str) -> Verdict:
    """Open ``port``, listen for BPG400 frames without sending anything, close it.

    ``gauge``: two valid frames of a known sensor type. ``foreign``: other traffic, or
    frames of an unknown sensor type (never listened to again while the port stays
    plugged in). ``silent``: nothing, or too few frames (a gauge without power, or one
    just powering up: retried later). ``unavailable``: the port would not open
    (retried later)."""
    try:
        ser = _open_serial(port)
    except Exception:  # noqa: BLE001  # silent-ok: a port that will not open is not ours now; retried later
        return Verdict("unavailable")
    try:
        listener = BPG400(ser)
        frames = listener.collect(PROBE_FRAMES, PROBE_LISTEN_S)
        heard = listener.received > 0
    except Exception:  # noqa: BLE001  # silent-ok: a port error mid-listen means no gauge answers here
        return Verdict("unavailable")
    finally:
        _close(ser)
    types = {f.sensor_type for f in frames}
    if frames and not types <= SENSOR_TYPES.keys():
        return Verdict("foreign")                         # a gauge, but not one we know
    if len(frames) >= PROBE_FRAMES and len(types) == 1:
        last = frames[-1]
        return Verdict("gauge", GaugeInfo(port, last.sensor_type, last.firmware,
                                          last.unit or UNITS[0]))
    return Verdict("silent" if frames or not heard else "foreign")


def _usb_interface(location) -> str:
    """The USB interface number in a pyserial port location ('1-1.2:1.1' -> '1')."""
    if not location or ":" not in location:
        return ""
    return location.rsplit(":", 1)[1].split(".")[-1]


def hardware_ident(info: GaugeInfo) -> str:
    """The gauge reports no serial number, so its identity is the USB adapter's serial
    (plus ':if<n>' for a non-zero interface of a multi-port adapter), else the port."""
    if not info.usb_serial:
        return info.port
    if info.usb_interface in ("", "0"):
        return info.usb_serial
    return f"{info.usb_serial}:if{info.usb_interface}"


# --------------------------------------------------------------------------- #
#  Device
# --------------------------------------------------------------------------- #
def _flag(id_: str, name: str) -> Source:
    return Source(id=id_, name=name, modality=Modality.STATUS, dtype="bool")


SOURCES = (
    # manual §2: 15 % of reading over 1e-8 ... 1e-2 mbar (the Bayard-Alpert range)
    Source(id="pressure", name="Pressure", unit="mbar", prefer_log=True,
           uncertainty=gauge_uncertainty("Bayard-Alpert")),
    Source(id="emission", name="Emission (0 off, 1 25 µA, 2 5 mA, 3 degas)",
           modality=Modality.STATUS),
    _flag("hot_cathode", "Hot cathode on"),
    _flag("degas", "Degas running"),
    _flag("adjusting", "1000 mbar adjustment"),
    _flag("sensor_error", "Sensor error"),
    _flag("pirani_warning", "Pirani adjusted poorly"),
    Source(id="error_code", name="Error code (5, 8, 9)", modality=Modality.STATUS),
)


class BPG400Device(BaseDevice):
    """An INFICON BPG400: pressure and status sources, degas and display-unit
    controls, and tags for sensor errors, degas and lost data."""

    driver = "inficon_bpg400"
    discoverable = True
    reconnectable = True            # a serial link: the supervisor reopens it

    _cache: dict = {}               # port -> Verdict
    _active_ports = PORTS_IN_USE    # shared across all serial drivers (arbiter)
    _cls_lock = SERIAL_LOCK

    def __init__(self, info: GaugeInfo):
        self._info = info
        self._port = info.port
        model = SENSOR_TYPES.get(info.sensor_type, "BPG400")
        sinks = (
            Sink(id="degas", name=f"Degas (3 min; only below {DEGAS_MAX_MBAR:g} mbar)",
                 kind=SinkKind.TOGGLE, value=False),
            Sink(id="display_unit", name="Display unit", kind=SinkKind.ENUM,
                 params=(Param("unit", "str", options=UNITS),), value=info.unit),
            Sink(id="store_unit", name="Store display unit (survives power-off)",
                 kind=SinkKind.ACTION),
        )
        super().__init__(
            instance_id=f"bpg400:{info.port}",
            name=f"INFICON {model}",
            interface=Interface(kind="rs232", params={"port": info.port, "baud": BAUD}),
            sources=SOURCES,
            sinks=sinks,
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=50.0, default_hz=1.0,
                             min_hz=0.1, max_hz=10.0),
            primary_source="pressure",
            hardware_id=f"BPG400:{hardware_ident(info)}",
            model=f"INFICON {model}",
            manufacturer="INFICON",
        )
        self._firmware = info.firmware
        self._gauge: Optional[BPG400] = None
        self._claimed = False                   # this device holds its port in the arbiter
        self._frame: Optional[Frame] = None
        self._frame_at = -math.inf
        self._prev: Optional[Frame] = None      # last frame, for tag transitions
        self._silent = False
        self._silent_msg: Optional[str] = None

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
            if not cls._claim(port):                      # a device took it meanwhile
                continue
            try:
                verdict = listen(port)                    # slow work outside the lock
            finally:
                cls._release(port)
            if verdict.info is not None:
                pinfo = ports[port]
                verdict.info.usb_serial = getattr(pinfo, "serial_number", None) or ""
                verdict.info.usb_interface = _usb_interface(getattr(pinfo, "location", None))
                log.info("inficon_bpg400: %s v%s at %s", SENSOR_TYPES[verdict.info.sensor_type],
                         verdict.info.firmware, port)
            if verdict.kind in ("silent", "unavailable"):
                verdict.retry_at = time.monotonic() + PROBE_RETRY_S
            with cls._cls_lock:
                if port not in cls._active_ports:
                    cls._cache[port] = verdict
        with cls._cls_lock:
            infos = [v.info for p, v in cls._cache.items()
                     if v.kind == "gauge" and v.info is not None and p not in cls._active_ports]
        return [cls(info) for info in infos]

    @classmethod
    def _claim(cls, port: str) -> bool:
        with cls._cls_lock:
            if port in cls._active_ports:
                return False
            cls._active_ports.add(port)
            return True

    @classmethod
    def _release(cls, port: str) -> None:
        with cls._cls_lock:
            cls._active_ports.discard(port)

    # -- lifecycle ---------------------------------------------------------------------
    def _connect(self) -> None:
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial not available")
        self._drop_link(None)                             # reconnect without a leak
        if not self._claimed:
            deadline = time.monotonic() + CLAIM_WAIT_S
            while not type(self)._claim(self._port):
                if time.monotonic() >= deadline:
                    raise OSError(f"{self._port} is in use")
                time.sleep(0.05)
            self._claimed = True
        try:
            gauge = BPG400(_open_serial(self._port), self._info.sensor_type)
        except Exception:
            self._unclaim()
            raise
        try:
            frame = gauge.latest(CONNECT_TIMEOUT_S)
        except Exception as exc:
            gauge.close()
            self._unclaim()
            if isinstance(exc, NoFrame):
                raise NoFrame(f"no data from the BPG400 on {self._port} "
                              "(gauge powered? RS232 TxD on pin 13?)") from exc
            raise
        self._gauge = gauge
        self._firmware = frame.firmware
        self._frame, self._frame_at, self._prev = None, -math.inf, None
        self._silent, self._silent_msg = False, None
        self._readback(frame)                             # controls show the real state
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)       # we hold it now

    def _disconnect(self) -> None:
        # Leave degas and the unit as they are: degas ends by itself after 3 minutes.
        self._drop_link(None)
        self._unclaim()

    def _unclaim(self) -> None:
        if self._claimed:
            self._claimed = False
            type(self)._release(self._port)

    def _drop_link(self, msg: Optional[str]) -> None:
        if msg is not None:
            self._last_error = msg
            log.warning("%s: link dropped: %s", self._instance_id, msg)
        gauge, self._gauge = self._gauge, None
        if gauge is not None:
            gauge.close()

    def _link_healthy(self) -> Optional[bool]:
        return self._gauge is not None

    def _port_present(self) -> bool:
        try:
            return self._port in {p.device for p in discovery_ports()}
        except Exception:  # noqa: BLE001  # silent-ok: an enumeration hiccup must not stall the reconnect; assume present
            return True

    def check(self) -> CheckResult:
        """Report the live gauge, or connect once to read it (then let go, unless the
        device is active and only its link had dropped: then it stays connected)."""
        n = len(self._sources)
        with self._guard():
            if self._gauge is not None:
                return CheckResult(True, f"{self._summary(self._frame)} · {n} sources", n)
            active = self._claimed
            try:
                self._connect()
            except Exception as exc:  # noqa: BLE001  # silent-ok: the failure IS the result, shown in the config GUI
                return CheckResult(False, f"Connection failed: {exc}")
            if active:
                return CheckResult(True, f"BPG400 v{self._firmware} sends data again · "
                                         f"{n} sources", n)
            try:
                return CheckResult(True, f"BPG400 v{self._firmware} sends data · {n} sources", n)
            finally:
                self._disconnect()

    def _summary(self, frame: Optional[Frame]) -> str:
        if frame is None:
            return f"BPG400 v{self._firmware}"
        return (f"BPG400 v{frame.firmware} · {frame.pressure_mbar():.2e} mbar · "
                f"emission {EMISSION_TEXT[frame.emission]}")

    # -- data plane --------------------------------------------------------------------
    def _refresh(self) -> None:
        """One frame per poll cycle (at most every half period); the io lock is held by
        the caller. Silence keeps the port open; a serial error drops the link."""
        now = time.monotonic()
        if now - self._frame_at < 0.5 / max(self._rate_hz or 1.0, 1e-3):
            return
        self._frame_at = now
        gauge = self._gauge
        if gauge is None:
            self._frame = None
            return
        try:
            frame = gauge.latest()
        except NoFrame:
            self._frame = None
            self._went_silent()
            return
        except Exception as exc:  # noqa: BLE001 — the port failed (adapter unplugged): link down
            self._frame = None
            self._drop_link(f"{type(exc).__name__}: {exc}")
            return
        self._seen(frame)

    def _seen(self, frame: Frame) -> None:
        if self._silent:
            self._silent = False
            if self._last_error == self._silent_msg:
                self._last_error = None
            self._tag("gauge-state", "info", "BPG400 sending data again", {})
        self._tag_changes(frame)
        self._readback(frame)
        self._frame = frame

    def _went_silent(self) -> None:
        if self._silent:
            return
        self._silent = True
        self._silent_msg = "no data from the gauge (power or RS232 cable?)"
        self._last_error = self._silent_msg
        self._tag("gauge-state", "warn", "BPG400 stopped sending data", {})

    def _read(self, source: Source):
        self._refresh()
        f = self._frame
        if f is None:
            return math.nan, 1
        sid = source.id
        if sid == "pressure":
            if f.sensor_error:
                return math.nan, 2                      # the gauge flags its value invalid
            p = f.pressure_mbar()
            return (p, 0) if math.isfinite(p) else (math.nan, 1)
        if sid == "emission":
            return float(f.emission), 0
        if sid == "hot_cathode":
            return float(f.emission != EMISSION_OFF), 0
        if sid == "degas":
            return float(f.emission == EMISSION_DEGAS), 0
        if sid == "adjusting":
            return float(f.adjusting), 0
        if sid == "sensor_error":
            return float(f.sensor_error), 0
        if sid == "pirani_warning":
            return float(f.error_code == ERR_PIRANI_ADJUST), 0
        if sid == "error_code":
            return float(f.error_code), 0
        return math.nan, 1

    def _readback(self, frame: Frame) -> None:
        """Show the gauge's real degas and unit state on the controls, whoever set it
        (degas ends by itself after 3 minutes)."""
        changed = False
        degas = frame.emission == EMISSION_DEGAS
        if self._sink_values.get("degas") != degas:
            self._sink_values["degas"] = degas
            changed = True
        unit = frame.unit
        if unit is not None and self._sink_values.get("display_unit") != unit:
            self._sink_values["display_unit"] = unit
            changed = True
        if changed:
            self._mark_sink_dirty()

    # -- control -----------------------------------------------------------------------
    def _write(self, sink: Sink, value) -> None:
        gauge = self._gauge
        if gauge is None:
            raise RuntimeError("BPG400 link is down")
        try:
            if sink.id == "degas":
                frame = self._set_degas(gauge, bool(value))
            elif sink.id == "display_unit":
                frame = self._set_unit(gauge, str(value))
            elif sink.id == "store_unit":
                frame = gauge.command("store_unit")
            else:
                raise KeyError(f"no sink {sink.id!r}")
        except (NoFrame, CommandError, KeyError, ValueError):
            raise
        except Exception as exc:  # noqa: BLE001 — the port failed mid-command: link down
            self._drop_link(f"{type(exc).__name__}: {exc}")
            raise
        self._seen(frame)
        self._frame_at = time.monotonic()

    @staticmethod
    def _set_degas(gauge: BPG400, on: bool) -> Frame:
        frame = gauge.latest()
        if (frame.emission == EMISSION_DEGAS) == on:
            return frame                                  # already in that state
        if on:
            p = frame.pressure_mbar()
            if frame.emission != EMISSION_5MA or not p < DEGAS_MAX_MBAR:
                raise ValueError(f"degas refused: needs 5 mA emission below "
                                 f"{DEGAS_MAX_MBAR:g} mbar (now {p:.2e} mbar, emission "
                                 f"{EMISSION_TEXT[frame.emission]})")
        gauge.command("degas_on" if on else "degas_off")
        try:
            return gauge.wait_for(lambda f: (f.emission == EMISSION_DEGAS) == on,
                                  CONFIRM_TIMEOUT_S)
        except CommandError as exc:
            raise CommandError(f"the gauge acknowledged degas {'on' if on else 'off'} "
                               f"but did not follow within {CONFIRM_TIMEOUT_S:g} s") from exc

    @staticmethod
    def _set_unit(gauge: BPG400, unit: str) -> Frame:
        if unit not in _UNIT_COMMAND:
            raise ValueError(f"unknown unit {unit!r}; one of {UNITS}")
        frame = gauge.latest()
        if frame.unit == unit:
            return frame
        gauge.command(_UNIT_COMMAND[unit])
        try:
            return gauge.wait_for(lambda f: f.unit == unit, CONFIRM_TIMEOUT_S)
        except CommandError as exc:
            raise CommandError(f"the gauge acknowledged unit {unit} but still shows "
                               f"another unit after {CONFIRM_TIMEOUT_S:g} s") from exc

    # -- tags --------------------------------------------------------------------------
    def _tag_changes(self, frame: Frame) -> None:
        """Sensor errors and degas tag as they start and end. The first frame after a
        connect is the baseline (a state already present shows on the sources)."""
        prev, self._prev = self._prev, frame
        if prev is None:
            return
        if frame.error_code != prev.error_code:
            code = frame.error_code
            if code:
                text = ERROR_TEXT.get(code, f"error code {code}")
                severity = "warn" if code == ERR_PIRANI_ADJUST else "critical"
                kind = "warning" if code == ERR_PIRANI_ADJUST else "alarm"
                self._tag(kind, severity, f"BPG400: {text}", {"error_code": code})
            else:
                self._tag("alarm", "info", "BPG400 error cleared",
                          {"error_code": 0, "was": prev.error_code})
        degas, was = frame.emission == EMISSION_DEGAS, prev.emission == EMISSION_DEGAS
        if degas != was:
            label = "BPG400 degas started" if degas else "BPG400 degas ended"
            self._tag("gauge-state", "info", label,
                      {"pressure_mbar": float(f"{frame.pressure_mbar():.3e}")})

    def _tag(self, kind: str, severity: str, label: str, payload: dict) -> None:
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


__all__ = ["BPG400", "BPG400Device", "Frame", "command_frame", "decode_frame", "listen",
           "scan"]
