"""Modbus RTU temperature module — the cheap RS-485 "temperature transmitter" boards
(a DS18B20 / PT100 probe behind a Modbus RTU slave) read through a USB–RS-485 adapter.

Protocol — the slice these modules implement, the same register map the lab's ROS 2
``temp_sensor_node`` reads::

    HOST → module :  <slave> 03 <reg hi> <reg lo> <count hi> <count lo> <crc lo> <crc hi>
    module → HOST :  <slave> 03 <byte count> <value hi> <value lo> … <crc lo> <crc hi>
                     <slave> 83 <exception code> <crc lo> <crc hi>          (on an error)

    holding register 0x0000   temperature, raw probe reading      int16, 0.1 °C per LSB
    holding register 0x000A   temperature, module-calibrated     int16, 0.1 °C per LSB

Line: 9600 baud, 8N1, slave address 1 by factory default (all three are set on the
module itself); one module per adapter, the way the lab wires them.

Production notes
  - **No pymodbus.** Function 0x03 plus CRC-16 is forty lines; a dependency that has
    renamed its slave-id keyword three times is not worth carrying for that.
  - **Discovery follows tpg256a**: each serial port is probed at most once, under a
    claim in the shared serial arbiter and never while anyone holds it; verdicts are
    cached, except for a port that was busy (probed again next pass). The
    probe is one register read at the default line settings — a port that answers a
    well-formed frame with the right slave, function and CRC is a module. A module
    re-addressed away from slave 1 is not discovered; the slave address is an option
    once the module is on the list.
  - **Self-healing** through the platform's reconnect supervisor (``reconnectable``):
    a transport failure (silence, a mangled frame, the adapter gone) drops the link
    and the supervisor reopens it while the port exists. A Modbus *exception*
    response (the module refusing a register) is a reading with status 2 and keeps
    the link: the module is there and answering.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, replace
from typing import Any, Optional

from ..core.base import BaseDevice
from ..core.identity import usb_serial_is_own
from ..core.device import (
    Device,
    Interface,
    Modality,
    Option,
    RateControl,
    RateMode,
    Source,
)
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import port_busy, posix_exclusive_kwargs
from .uncertainty_specs import MODBUS_TEMP

try:
    import serial as _pyserial
    import serial.tools.list_ports as _list_ports  # noqa: F401 — loads the submodule
    HAVE_SERIAL = True
except ImportError:  # pragma: no cover
    _pyserial = None
    HAVE_SERIAL = False
# Typed Any on purpose: every use is behind HAVE_SERIAL, which pyright cannot see.
serial: Any = _pyserial

log = logging.getLogger("devices.modbus_temp")

# --- protocol constants ------------------------------------------------------ #
FC_READ_HOLDING = 0x03
REG_RAW = 0x0000              # raw probe reading
REG_CALIBRATED = 0x000A       # module-calibrated reading
REGISTERS = {"raw": REG_RAW, "cal": REG_CALIBRATED}

DEFAULT_BAUD = 9600
DEFAULT_PARITY = "N"
DEFAULT_SLAVE = 1
DEFAULT_SCALE = 0.1           # °C per LSB
READ_TIMEOUT_S = 0.6          # a module answers within tens of ms; adapters add latency
RETRY_PAUSE_S = 0.05          # > 3.5 character times at 9600 baud (~4 ms): a clean gap

# Modbus exception codes (the ones a sensor module can plausibly return).
EXCEPTION_TEXT = {
    1: "illegal function",
    2: "illegal data address",
    3: "illegal data value",
    4: "slave device failure",
    5: "acknowledge",
    6: "slave device busy",
}


class ProtocolError(Exception):
    """A transport-level failure: silence, a short or mangled frame, a wrong echo."""


class ModbusError(ProtocolError):
    """The module answered with a Modbus exception response (function | 0x80)."""

    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Modbus exception {code}: {EXCEPTION_TEXT.get(code, 'unknown')}")


def crc16(data: bytes) -> int:
    """Modbus CRC-16 (polynomial 0xA001, initial 0xFFFF), as an int. On the wire it
    follows the frame low byte first."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def frame(slave: int, function: int, payload: bytes) -> bytes:
    """A complete RTU frame: address, function, payload, CRC (low byte first)."""
    body = bytes((slave, function)) + payload
    return body + crc16(body).to_bytes(2, "little")


def read_holding_request(slave: int, start: int, count: int) -> bytes:
    return frame(slave, FC_READ_HOLDING,
                 start.to_bytes(2, "big") + count.to_bytes(2, "big"))


def to_int16(raw: int) -> int:
    """A 16-bit register as a signed value (two's complement)."""
    raw &= 0xFFFF
    return raw - 0x10000 if raw & 0x8000 else raw


def _check_crc(data: bytes) -> None:
    if len(data) < 4:
        raise ProtocolError(f"short frame: {data!r}")
    if crc16(data[:-2]) != int.from_bytes(data[-2:], "little"):
        raise ProtocolError(f"bad CRC: {data!r}")


@dataclass
class ModuleInfo:
    """What a probe learned about a port — enough to build the device."""
    port: str
    baud: int = DEFAULT_BAUD
    parity: str = DEFAULT_PARITY
    slave: int = DEFAULT_SLAVE
    raw: int = 0                  # the register value the probe read (a sanity check)
    serial: str = ""              # USB serial number (port-independent identity)
    usb_interface: str = ""       # USB interface of the port ('' when unknown)


# --------------------------------------------------------------------------- #
#  Low-level serial link
# --------------------------------------------------------------------------- #
class _RtuLink:
    """One Modbus RTU exchange at a time over an open ``serial.Serial``."""

    def __init__(self, ser, port: str, baud: int, parity: str):
        self.ser = ser
        self.port = port
        self.baud = baud
        self.parity = parity

    def _discard_input(self) -> None:
        try:
            self.ser.reset_input_buffer()
        except OSError:                 # silent-ok: best-effort flush before/after a frame
            pass

    def read_holding(self, slave: int, start: int, count: int = 1) -> list[int]:
        """Read ``count`` holding registers from ``slave`` starting at ``start``.
        Raises ``ModbusError`` for an exception response and ``ProtocolError`` for
        anything that is not a well-formed reply from that slave."""
        self._discard_input()
        self.ser.write(read_holding_request(slave, start, count))
        self.ser.flush()
        head = bytes(self.ser.read(3))        # address, function, byte count | exception
        if not head:
            raise ProtocolError("no response")
        if len(head) < 3:
            raise ProtocolError(f"short reply: {head!r}")
        if head[0] != slave:
            raise ProtocolError(f"reply from slave {head[0]}, asked {slave}")
        if head[1] == (FC_READ_HOLDING | 0x80):
            data = head + bytes(self.ser.read(2))
            _check_crc(data)
            raise ModbusError(head[2])
        if head[1] != FC_READ_HOLDING:
            raise ProtocolError(f"unexpected function {head[1]:#04x} in {head!r}")
        n = head[2]
        if n != 2 * count:
            raise ProtocolError(f"byte count {n} for {count} register(s)")
        tail = bytes(self.ser.read(n + 2))
        if len(tail) < n + 2:
            raise ProtocolError(f"truncated reply: {(head + tail)!r}")
        data = head + tail
        _check_crc(data)
        return [int.from_bytes(data[3 + 2 * i:5 + 2 * i], "big") for i in range(count)]

    def read_register(self, slave: int, register: int, attempts: int = 3) -> int:
        """One register as a signed 16-bit value, retrying transient line glitches
        (silence, a cut or mangled frame). A Modbus exception is the module's
        answer, not a glitch: it is raised at once. ``ProtocolError`` once every
        attempt failed."""
        last: Optional[Exception] = None
        for _ in range(attempts):
            try:
                return to_int16(self.read_holding(slave, register, 1)[0])
            except ModbusError:
                raise
            except ProtocolError as exc:
                last = exc
                self._discard_input()
                time.sleep(RETRY_PAUSE_S)
        raise ProtocolError(f"register {register:#06x} failed after {attempts}: {last}")

    def close(self) -> None:
        try:
            self.ser.close()
        except OSError:                 # silent-ok: closing a port that is already gone
            pass


_PARITY = {"N": "N", "E": "E", "O": "O"}


def _open_serial(port: str, baud: int, parity: str = DEFAULT_PARITY,
                 timeout: float = READ_TIMEOUT_S):
    return serial.Serial(
        port, baud, bytesize=serial.EIGHTBITS, parity=_PARITY.get(parity, "N"),
        stopbits=serial.STOPBITS_ONE, timeout=timeout, write_timeout=timeout,
        **posix_exclusive_kwargs())


def _usb_interface(location) -> str:
    """The USB interface number in a pyserial port location ('1-1.2:1.1' on Linux,
    '1-1.2:x.1' on Windows: '1'); '' when the location names none. (The tpg256a
    rule, kept identical so ids agree across drivers.)"""
    if not location or ":" not in location:
        return ""
    return location.rsplit(":", 1)[1].split(".")[-1]


def hardware_ident(info: ModuleInfo) -> str:
    """The adapter part of the hardware id: the USB serial, else the port; a port on
    a non-zero USB interface of a multi-port adapter adds ':if<n>' (the tpg256a
    rule, kept identical so ids agree across drivers)."""
    if not info.serial:
        return info.port
    if info.usb_interface in ("", "0"):
        return info.serial
    return f"{info.serial}:if{info.usb_interface}"


def probe_port(port: str, baud: int = DEFAULT_BAUD, parity: str = DEFAULT_PARITY,
               slave: int = DEFAULT_SLAVE) -> Optional[ModuleInfo]:
    """Identify a module on ``port`` at the default line settings: open, read the
    raw temperature register once (two tries: the first frame after opening an
    adapter is sometimes lost), *close*. None when the port cannot be opened or
    nothing speaking this protocol answers; an open that fails because the port is
    busy (``port_busy``) raises instead, so discovery caches no verdict."""
    try:
        ser = _open_serial(port, baud, parity)
    except Exception as exc:  # noqa: BLE001 — a port that will not open is not ours…
        if port_busy(exc):
            raise                           # …unless someone holds it: no verdict yet
        return None
    link = _RtuLink(ser, port, baud, parity)
    try:
        time.sleep(0.15)                    # adapter settles after open
        for _ in range(2):
            try:
                raw = link.read_holding(slave, REG_RAW, 1)[0]
                return ModuleInfo(port, baud, parity, slave, to_int16(raw))
            except ModbusError:
                return ModuleInfo(port, baud, parity, slave)   # a slave answered
            except ProtocolError:
                time.sleep(RETRY_PAUSE_S)
    except Exception:  # noqa: BLE001  # silent-ok: a port error mid-probe means no module answers here
        return None
    finally:
        link.close()
    return None


def list_ports() -> list[str]:
    if not HAVE_SERIAL:
        return []
    return [p.device for p in serial.tools.list_ports.comports()]


# --------------------------------------------------------------------------- #
#  Device
# --------------------------------------------------------------------------- #
def _parse_float(value, name: str) -> float:
    try:
        f = float(str(value).strip())
    except ValueError:
        raise ValueError(f"{name}: {value!r} is not a number") from None
    if not math.isfinite(f):
        raise ValueError(f"{name}: {value!r} is not finite")
    return f


def _parse_slave(value) -> int:
    text = str(value).strip()
    try:
        n = int(text, 16 if text.lower().startswith("0x") else 10)
    except ValueError:
        raise ValueError(f"slave address: {value!r} is not an integer") from None
    if not 1 <= n <= 247:
        raise ValueError(f"slave address {n} outside 1–247")
    return n


class ModbusTempDevice(BaseDevice):
    driver = "modbus_temp"
    discoverable = True
    reconnectable = True             # a physical serial link: the supervisor reopens it

    _cache: dict = {}                # port -> ModuleInfo | None
    _active_ports = PORTS_IN_USE     # shared across all serial drivers (arbiter)
    _cls_lock = SERIAL_LOCK

    def __init__(self, info: ModuleInfo):
        self._info = info
        self._port = info.port
        self._baud = info.baud
        self._parity = info.parity
        self._slave = info.slave
        self._register = REG_RAW
        self._scale = DEFAULT_SCALE
        self._offset = 0.0
        sources = [
            Source(id="temperature", name="Temperature", unit="°C",
                   modality=Modality.SCALAR, uncertainty=MODBUS_TEMP),
        ]
        options = [
            Option("slave_id", "Slave address (1–247)", value=str(info.slave), kind="text"),
            Option("register", "Register",
                   choices=(("raw", "Raw probe reading (0x0000)"),
                            ("cal", "Module-calibrated (0x000A)")),
                   value="raw"),
            Option("scale", "Scale (°C per LSB)", value=str(DEFAULT_SCALE), kind="text"),
            Option("offset", "Offset (°C)", value="0.0", kind="text"),
        ]
        super().__init__(
            instance_id=f"modbus_temp:{info.port}",
            name="Modbus temperature",
            interface=Interface(kind="modbus_rtu",
                                params={"port": info.port, "baud": info.baud,
                                        "parity": info.parity, "slave": info.slave}),
            sources=sources,
            options=options,
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=5.0,
                             default_hz=1.0, min_hz=0.1, max_hz=5.0),
            primary_source="temperature",
            hardware_id=f"MODBUS-TEMP:{hardware_ident(info)}",
            port_identity=not usb_serial_is_own(info.serial),
            model="Modbus RTU temperature module",
        )
        self._link: Optional[_RtuLink] = None
        self._port_claim = PortClaim(info.port)   # held while connected (arbiter)

    # -- discovery -----------------------------------------------------------
    @classmethod
    def discover(cls) -> list["Device"]:
        if not HAVE_SERIAL:
            return []
        ports = discovery_ports()
        serials = {p.device: (p.serial_number or "") for p in ports}
        ifaces = {p.device: _usb_interface(getattr(p, "location", None)) for p in ports}
        present = set(serials)
        with cls._cls_lock:
            for p in [p for p in cls._cache if p not in present]:
                del cls._cache[p]
            to_probe = [p for p in present
                        if p not in cls._cache and p not in cls._active_ports]
        for p in to_probe:                      # slow work outside the lock, under a claim
            # never sure: any Modbus slave at address 1 answers this read
            ran, res = probe_claimed(p, probe_port, who=cls.driver, sure=lambda _res: False)
            if not ran:
                continue                        # claimed or busy: no verdict, next pass
            if res is not None:
                res.serial = serials.get(p, "")
                res.usb_interface = ifaces.get(p, "")
            with cls._cls_lock:
                if p not in cls._active_ports:
                    cls._cache[p] = res
        with cls._cls_lock:
            results = [r for r in cls._cache.values() if r is not None]
        return [cls(r) for r in results]

    # -- lifecycle -----------------------------------------------------------
    def _connect(self) -> None:
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial not available")
        if self._link is not None:              # already connected (check()): a second open of
            self._link.close()                  # the port is refused, on Linux too
            self._link = None
        # claim before opening (waits for a discovery probe in flight); kept while
        # connected, released if the open fails
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        try:
            ser = _open_serial(self._port, self._baud, self._parity)
        except BaseException:
            self._port_claim.release()
            raise
        self._link = _RtuLink(ser, self._port, self._baud, self._parity)
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)   # we hold it now

    def _disconnect(self) -> None:
        with self._io_lock:
            if self._link is not None:
                self._link.close()
                self._link = None
        self._port_claim.release()

    def _drop_link(self, msg: str) -> None:
        """Close the link after a transport failure (the supervisor reopens it). Logged
        once per drop: the next read returns at once while the link is down."""
        self._last_error = msg
        log.warning("%s: link dropped — %s", self._instance_id, msg)
        if self._link is not None:
            self._link.close()
            self._link = None

    # -- reconnect supervisor hooks ------------------------------------------
    def _link_healthy(self) -> Optional[bool]:
        """DOWN once a transport failure dropped the link (never for a value or a
        Modbus exception response); alive otherwise."""
        return self._link is not None

    def _port_present(self) -> bool:
        if not HAVE_SERIAL:
            return False
        try:
            return self._port in {p.device for p in serial.tools.list_ports.comports()}
        except Exception:  # noqa: BLE001  # silent-ok: an enumeration hiccup must not stall the reconnect; assume present
            return True

    # -- configuration -------------------------------------------------------
    def _on_option(self, key: str, value) -> None:
        """Parse and apply one option; a bad value raises and set_option restores
        the previous text. Nothing is written to the module — all four are host-side
        (which register to ask for, who to ask, how to scale the answer)."""
        if key == "slave_id":
            self._slave = _parse_slave(value)
            self._interface = replace(self._interface,
                                      params={**self._interface.params, "slave": self._slave})
        elif key == "register":
            self._register = REGISTERS[value]       # set_option refuses other values
        elif key == "scale":
            self._scale = _parse_float(value, "scale")
        elif key == "offset":
            self._offset = _parse_float(value, "offset")

    # -- data plane ----------------------------------------------------------
    def _read(self, source: Source):
        with self._io_lock:
            link = self._link
            if link is None:
                return math.nan, 1
            try:
                raw = link.read_register(self._slave, self._register)
            except ModbusError as exc:      # the module refused: it is there, keep the link
                self._last_error = str(exc)
                return math.nan, 2
            except Exception as exc:        # noqa: BLE001 — silence/garbage/port gone: link down
                self._drop_link(f"{type(exc).__name__}: {exc}")
                return math.nan, 1
        if self._last_error is not None and self._last_error.startswith("Modbus exception"):
            self._last_error = None         # the module answers again
        return raw * self._scale + self._offset, 0
