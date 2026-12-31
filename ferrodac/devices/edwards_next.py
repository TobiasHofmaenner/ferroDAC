"""Edwards nEXT turbomolecular pump (nEXT85 and the rest of the nEXT-P1/P2/P3 drive
family) over the pump's micro-USB service port.

The port is an FTDI UART bridge programmed with Edwards' own USB ids (vendor 0x25CD;
product 0x0010 on the nEXT85) speaking **Modbus RTU at 38400 baud, 8E1, slave 1**: the
link Edwards' nST2 PC software uses. None of it is in the pump manual (B8G0-00-880),
which documents only the ASCII protocol on the 15-way logic connector. The line
settings, register map, scaling and status/alarm bit meanings below come from nST2
v1.5.2 (its embedded ``device_profiles.json``, ``drive_regs.json`` and
``alerts_config.json`` and the ``EdwardsPumpDevice`` status enum) and were checked
against a nEXT85iD (parameter set D39659643 D, control software build 1.1.04).

Two transports reach the same bridge; discovery picks whichever the OS offers:

* **serial**: a COM port / tty, when an OS driver is bound to the bridge: Windows
  (the FTDI VCP driver Windows Update installs for Edwards' ids, which is how nST2
  talks to it) or Linux after ``echo 25cd 0010 > /sys/bus/usb-serial/drivers/
  ftdi_sio/new_id``. Opened exclusively.
* **usb**: raw USB through pyusb/libusb when no driver is bound, the normal case on
  Linux and macOS (the custom vendor id means no tty appears). The bridge prefixes
  every bulk-IN packet with two FTDI modem-status bytes; the transport strips them.
  Needs read/write access to the USB device: root, or a udev rule such as
  ``SUBSYSTEM=="usb", ATTR{idVendor}=="25cd", MODE="0666"``.

Discovery
  Candidates are found by **vendor id only**, never by probing foreign ports: serial
  ports whose USB vendor is Edwards, plus raw USB devices of that vendor that no OS
  driver owns (a bridge with a tty is reached through the tty, so one pump is never
  listed twice). Each candidate is probed while claimed in the shared serial arbiter:
  slave ids 1-3 are tried (nST2 scans the same range) for the type string at input
  register 0x0400; only an answer starting ``nEXT`` is a pump. The pump's own serial
  number (register 0x0418) is the hardware id, since the bridge reports no USB serial:
  a pump moved to another port or machine keeps its UUID. Verdicts are cached per
  candidate: a pump while it stays plugged in, another Edwards product (an nXDS
  scroll pump shares the bridge) for good, and "no answer" / "access denied" / "busy"
  only for a back-off, so a pump that is powered up later, or whose permissions are
  fixed, is found without a restart.

Hazards (encoded here, not left to the operator)
  * **Read-only by construction.** Only Modbus function 0x04 (read input registers)
    is ever framed: this driver cannot start, stop, vent or reconfigure the pump.
  * The manual (section 2.4.1) warns against using the USB port while the pump's
    24-48 V supply is off, which risks the controller's memory. The bridge is
    bus-powered, so it enumerates either way; a silent pump is therefore re-probed
    only every ``SILENT_RETRY_S`` and the reconnect supervisor backs off for
    ``reconnect_backoff``, never polling an unpowered controller at the data rate.
  * A reconnect re-reads the serial number and refuses a different pump on the same
    port, so one pump's history never continues under another's UUID.

Scaling: a value register holds ``raw / 32768 x FSV``; the full-scale values sit at
0x0040-0x0044 (frequency, voltage, current, temperature, analogue). Power uses
``V_fsv x I_fsv``, which matches link voltage x current against the link-power
register on the real pump. Temperatures are signed.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from ..core.base import BaseDevice
from ..core.device import (
    CheckResult,
    Device,
    Interface,
    Modality,
    RateControl,
    RateMode,
    Source,
)
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import port_busy
from ..core.tag import ORIGIN_DEVICE, Marker, color_for

try:
    import serial as _pyserial
    import serial.tools.list_ports as _list_ports  # noqa: F401 — loads the submodule
    HAVE_SERIAL = True
except ImportError:  # pragma: no cover
    _pyserial = None
    HAVE_SERIAL = False

try:
    import usb.core as _usb_core
    import usb.util as _usb_util
    HAVE_USB = True
except ImportError:  # pragma: no cover
    _usb_core = _usb_util = None
    HAVE_USB = False

# Typed Any on purpose: every use is behind HAVE_SERIAL / HAVE_USB, which pyright cannot see.
serial: Any = _pyserial
usb_core: Any = _usb_core
usb_util: Any = _usb_util

log = logging.getLogger("devices.edwards_next")

# --- the link -------------------------------------------------------------------- #
VID_EDWARDS = 0x25CD
PID_NEXT85 = 0x0010            # the one product id seen so far; any Edwards pid is probed
BAUD = 38400
SLAVES = (1, 2, 3)             # nST2's default scan range (MinDeviceID..MaxDeviceID)
FC_READ_INPUT = 0x04
READ_TIMEOUT_S = 0.4           # replies come within a few ms; the bridge adds <= 16 ms
PROBE_TIMEOUT_S = 0.25         # discovery: a silent candidate costs ~1 s, not the pass
RETRY_PAUSE_S = 0.03           # > 3.5 character times at 38400 baud (~1 ms)

# FTDI vendor requests (the raw-USB transport configures the bridge itself)
_SIO_RESET, _SIO_FLOW_CTRL, _SIO_SET_BAUD, _SIO_SET_DATA = 0, 2, 3, 4
_FTDI_BAUD_38400 = 0xC04E      # 3 MHz / 78.125
_FTDI_8E1 = 0x0208             # 8 data bits | even parity (2 << 8) | 1 stop bit
_FTDI_PURGE_RX, _FTDI_PURGE_TX = 1, 2
_FTDI_STATUS_BYTES = 2         # modem + line status at the head of every IN packet

# --- discovery back-off (seconds before a candidate is probed again) -------------- #
SILENT_RETRY_S = 15.0          # nothing answered: unpowered or booting
DENIED_RETRY_S = 30.0          # no permission to open it
BUSY_RETRY_S = 10.0            # another program holds it (nST2, a monitor)

# --- registers (input registers, function 0x04) ----------------------------------- #
REG_APPLICATION = 0x0010       # 15  "NEXT85ID CF63 NW16/NW16 80W"
REG_SOFTWARE_NO = 0x0030       # 8   control software drawing number
REG_FSV = 0x0040               # 5   full-scale values: F, V, I, T, analogue
REG_STATUS = 0x0060            # 5   status01, status02, warning, latched fault, fault
REG_TELEMETRY = 0x0070         # 16  speed reference .. motor current limit
REG_RUN_SPEED = 0x00E0         # 1   full (run) speed
REG_TYPE = 0x0400              # 4   "nEXT-P1 " (the start of a 15-register field)
REG_PART_NO = 0x0410           # 8   pump cartridge drawing number
REG_PUMP_SERIAL = 0x0418       # 7   pump serial number (the hardware id)
REG_TEMPERATURES = 0x0701      # 2   pump body, impeller (rotor)
REG_SOFTWARE_BUILD = 0x18D0    # 15  "Build: 1.1.04"
REG_DRIVE_SERIAL = 0x1928      # 7   drive (controller) serial number
REG_COUNTERS = 0x1CC0          # 4   run seconds (hi, lo), start/stop cycles, remaining
COUNTER_REFRESH_S = 30.0       # the counters change slowly: not every poll cycle

# Status 01 (nST2 EdwardsPumpDevice.Pump.StatusRegister)
ST_DECELERATING, ST_ACCELERATING, ST_STANDBY, ST_NORMAL = 0x01, 0x02, 0x04, 0x08

# Warning (0x62) and fault (0x63 latched / 0x64 active) bits, nST2 alerts_config.json.
# nST2 shares the table across pump families, so a few meanings appear on two bits.
WARNING_BITS = {
    0x0001: "motor temperature low", 0x0002: "inverter temperature low",
    0x0008: "power down (supply collapsed)", 0x0010: "power down (supply collapsed)",
    0x0020: "motor temperature high", 0x0040: "inverter heatsink temperature high",
    0x0080: "inverter processor temperature high", 0x0100: "missing phase",
    0x0200: "motor temperature high", 0x0400: "inverter heatsink temperature high",
    0x0800: "inverter processor temperature high",
    0x4000: "motor overload (pump seized / overload)", 0x8000: "inverter self-test warning",
}
FAULT_BITS = {
    0x0001: "internal inverter control fault", 0x0002: "supply voltage high",
    0x0004: "over-current trip", 0x0008: "inverter over-temperature trip",
    0x0010: "inverter under-temperature trip", 0x0020: "inverter output short circuit",
    0x0040: "EMS activated", 0x0080: "missing phase", 0x0100: "inverter PWM trip",
    0x0200: "inverter self-test fault", 0x0800: "no inverter parameter set loaded",
    0x1000: "inverter self-test / pre-charge fault", 0x2000: "inverter self-test fault",
    0x4000: "overload timeout (pump seized / overload)",
    0x8000: "acceleration timeout (pump seized / overload)",
}

EXCEPTION_TEXT = {1: "illegal function", 2: "illegal data address",
                  3: "illegal data value", 4: "slave device failure",
                  5: "acknowledge", 6: "slave device busy"}

UDEV_HINT = ('give your user access to the pump\'s USB bridge, e.g. a udev rule '
             'SUBSYSTEM=="usb", ATTR{idVendor}=="25cd", MODE="0666"')

# --- Windows: an attached Edwards device with no driver bound --------------------- #
# Without the vendor's driver Windows shows the pump in Device Manager with a problem
# code and no COM port appears, so discovery would stay silent forever. Edwards
# publishes the driver on Windows Update (Microsoft Update Catalog: "Edwards Ltd -
# Other hardware - Edwards nEXT Turbo Pump" + "Edwards USB Serial Interface"); a box
# that cannot fetch drivers from Windows Update needs it installed by hand.
PNP_CHECK_S = 30.0             # how often discovery asks Windows about driverless devices
# The one signed package (verified 2026-12-01: it holds BOTH halves, Edwardsbus.inf for
# the USB bridge and Edwardsport.inf for the COM port; sha256 021d0b8d…).
DRIVER_CAB = ("https://catalog.s.download.windowsupdate.com/c/msdownload/update/driver/"
              "drvs/2016/09/20930100_d2ec43a569af5108ad41e5023e98f2c5306687e0.cab")
DRIVER_HINT = (
    "Windows has no working driver for it, so no COM port appears and the pump cannot "
    "be reached. Edwards publishes the driver on Windows Update only: in Device Manager "
    "right-click the device > Update driver > 'Search automatically' (needs internet "
    "access). Offline: download 'Edwards nEXT Turbo Pump' from "
    "catalog.update.microsoft.com (the package is " + DRIVER_CAB + "), then as "
    "administrator `expand -F:* <file>.cab C:\\EdwardsDriver` and `pnputil /add-driver "
    "C:\\EdwardsDriver\\*.inf /install` (or Update driver > 'Browse my computer' > that "
    "folder). A 'USB Serial Port (COMn)' then appears and ferroDAC finds the pump on "
    "its next discovery pass.")
PNP_PROBLEMS = {1: "not configured", 10: "device cannot start", 22: "disabled",
                28: "no driver installed", 43: "reported a problem (code 43)",
                52: "driver not signed / blocked"}
_pnp_next = 0.0                # monotonic time of the next driver check
_pnp_warned: set = set()       # instance ids already reported


# =================================================================================== #
#  Controller layer: no ferroDAC, no Qt. The wire protocol lives here.
# =================================================================================== #
class ProtocolError(Exception):
    """A transport-level failure: silence, a short or mangled frame, a wrong echo."""


class ModbusError(ProtocolError):
    """The pump answered with a Modbus exception response (function | 0x80)."""

    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Modbus exception {code}: {EXCEPTION_TEXT.get(code, 'unknown')}")


class NotANextPump(Exception):
    """Something answered, but it is not a nEXT turbo (another Edwards product)."""


class WrongPumpError(RuntimeError):
    """The port now answers with a different pump than the one this device is."""


class TransportBusy(OSError):
    """Another program holds the USB bridge."""


def crc16(data: bytes) -> int:
    """Modbus CRC-16 (polynomial 0xA001, initial 0xFFFF); low byte first on the wire."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def read_input_request(slave: int, start: int, count: int) -> bytes:
    """A function-0x04 request frame: the only frame this driver ever sends."""
    body = bytes((slave, FC_READ_INPUT)) + start.to_bytes(2, "big") + count.to_bytes(2, "big")
    return body + crc16(body).to_bytes(2, "little")


def to_int16(raw: int) -> int:
    raw &= 0xFFFF
    return raw - 0x10000 if raw & 0x8000 else raw


def words_to_text(words) -> str:
    """A string register field: two ASCII characters per register, high byte first,
    padded with spaces or NULs. Non-printable bytes are dropped."""
    raw = b"".join((w & 0xFFFF).to_bytes(2, "big") for w in words)
    text = "".join(chr(b) for b in raw if 0x20 <= b < 0x7F)
    return " ".join(text.split())


def decode_bits(word: int, table: dict) -> list[str]:
    return [table.get(1 << i, f"bit {i}") for i in range(16) if word & (1 << i)]


class SerialTransport:
    """The bridge as an open ``serial.Serial`` (a COM port / tty)."""

    def __init__(self, ser):
        self.ser = ser

    def write(self, data: bytes) -> None:
        self.ser.write(data)
        self.ser.flush()

    def read(self, n: int, timeout: float) -> bytes:
        self.ser.timeout = timeout
        return bytes(self.ser.read(n))

    def discard_input(self) -> None:
        try:
            self.ser.reset_input_buffer()
        except OSError:                 # silent-ok: best-effort flush before a frame
            pass

    def close(self) -> None:
        try:
            self.ser.close()
        except OSError:                 # silent-ok: closing a port that is already gone
            pass


class UsbTransport:
    """The bridge as a raw pyusb device: configures the FTDI UART (38400 8E1, no flow
    control) and strips the two modem-status bytes from every bulk-IN packet."""

    def __init__(self, dev):
        self.dev = dev
        self._buf = bytearray()
        try:
            try:
                cfg = dev.get_active_configuration()
            except usb_core.USBError:
                dev.set_configuration()
                cfg = dev.get_active_configuration()
            intf = cfg[(0, 0)]
            self._ep_in = self._endpoint(intf, usb_util.ENDPOINT_IN)
            self._ep_out = self._endpoint(intf, usb_util.ENDPOINT_OUT)
            self._packet = int(self._ep_in.wMaxPacketSize) or 64
            usb_util.claim_interface(dev, 0)
            for req, value in ((_SIO_SET_BAUD, _FTDI_BAUD_38400), (_SIO_SET_DATA, _FTDI_8E1),
                               (_SIO_FLOW_CTRL, 0), (_SIO_RESET, _FTDI_PURGE_RX),
                               (_SIO_RESET, _FTDI_PURGE_TX)):
                dev.ctrl_transfer(0x40, req, value, 0, None, timeout=1000)
        except usb_core.USBError as exc:
            usb_util.dispose_resources(dev)
            errno = getattr(exc, "errno", None)
            if errno in (13, 1):        # EACCES / EPERM
                raise PermissionError(f"no permission to open the USB bridge: {UDEV_HINT}") from exc
            if errno == 16:             # EBUSY
                raise TransportBusy("the USB bridge is held by another program "
                                    "(nST2, a monitor?)") from exc
            raise OSError(f"USB bridge setup failed: {exc}") from exc

    @staticmethod
    def _endpoint(intf, direction):
        ep = usb_util.find_descriptor(
            intf, custom_match=lambda e: usb_util.endpoint_direction(e.bEndpointAddress) == direction
            and usb_util.endpoint_type(e.bmAttributes) == usb_util.ENDPOINT_TYPE_BULK)
        if ep is None:
            raise OSError("the USB bridge has no bulk endpoints")
        return ep

    def write(self, data: bytes) -> None:
        try:
            self._ep_out.write(data, timeout=1000)
        except usb_core.USBError as exc:
            raise OSError(f"USB write failed: {exc}") from exc

    def read(self, n: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                data = bytes(self._ep_in.read(self._packet, timeout=max(1, int(min(remaining, 0.05) * 1000))))
            except usb_core.USBTimeoutError:
                continue
            except usb_core.USBError as exc:
                raise OSError(f"USB read failed: {exc}") from exc
            for i in range(0, len(data), self._packet):
                self._buf += data[i + _FTDI_STATUS_BYTES:i + self._packet]
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def discard_input(self) -> None:
        self._buf.clear()
        try:
            self.dev.ctrl_transfer(0x40, _SIO_RESET, _FTDI_PURGE_RX, 0, None, timeout=1000)
        except usb_core.USBError:       # silent-ok: best-effort purge; a dead link fails the next write
            pass

    def close(self) -> None:
        try:
            usb_util.release_interface(self.dev, 0)
        except usb_core.USBError:       # silent-ok: releasing a device that is already gone
            pass
        usb_util.dispose_resources(self.dev)


class NextLink:
    """Modbus RTU function 0x04 against one slave, over a transport. Every request
    starts with the input discarded, so a late reply to a timed-out request can never
    be read as the answer to the next one."""

    def __init__(self, transport, slave: int = 1, timeout: float = READ_TIMEOUT_S):
        self.transport = transport
        self.slave = slave
        self.timeout = timeout

    def read_input(self, start: int, count: int) -> list[int]:
        t = self.transport
        t.discard_input()
        t.write(read_input_request(self.slave, start, count))
        head = t.read(3, self.timeout)
        if not head:
            raise ProtocolError("no response")
        if len(head) < 3:
            raise ProtocolError(f"short reply: {head!r}")
        if head[0] != self.slave:
            raise ProtocolError(f"reply from slave {head[0]}, asked {self.slave}")
        if head[1] == (FC_READ_INPUT | 0x80):
            data = head + t.read(2, self.timeout)
            self._check_crc(data)
            raise ModbusError(head[2])
        if head[1] != FC_READ_INPUT:
            raise ProtocolError(f"unexpected function {head[1]:#04x}")
        if head[2] != 2 * count:
            raise ProtocolError(f"byte count {head[2]} for {count} register(s)")
        tail = t.read(head[2] + 2, self.timeout)
        if len(tail) < head[2] + 2:
            raise ProtocolError(f"truncated reply: {(head + tail)!r}")
        data = head + tail
        self._check_crc(data)
        return [int.from_bytes(data[3 + 2 * i:5 + 2 * i], "big") for i in range(count)]

    def read(self, start: int, count: int, attempts: int = 3) -> list[int]:
        """``read_input`` retrying transient line glitches. A Modbus exception is the
        pump's answer, not a glitch: raised at once."""
        last: Optional[Exception] = None
        for _ in range(attempts):
            try:
                return self.read_input(start, count)
            except ModbusError:
                raise
            except ProtocolError as exc:
                last = exc
                time.sleep(RETRY_PAUSE_S)
        raise ProtocolError(f"register {start:#06x} failed after {attempts} tries: {last}")

    @staticmethod
    def _check_crc(data: bytes) -> None:
        if len(data) < 5 or crc16(data[:-2]) != int.from_bytes(data[-2:], "little"):
            raise ProtocolError(f"bad CRC: {data!r}")


@dataclass
class PumpIdentity:
    pump_type: str                  # "nEXT-P1"
    application: str = ""           # "NEXT85ID CF63 NW16/NW16 80W"
    part_number: str = ""           # "B8G211C01"
    serial: str = ""                # pump serial number
    drive_serial: str = ""          # controller serial number
    software: str = ""              # "D39659611 A, Build: 1.1.04"

    @property
    def hardware_id(self) -> str:
        """The pump's serial, else the controller's; '' when it reports neither."""
        if _valid_id(self.serial):
            return self.serial
        if _valid_id(self.drive_serial):
            return f"drive-{self.drive_serial}"
        return ""

    @property
    def short_model(self) -> str:
        """'nEXT85ID' from 'NEXT85ID CF63 NW16/NW16 80W'; the type string otherwise."""
        first = self.application.split(" ")[0] if self.application else ""
        if first.upper().startswith("NEXT"):
            return "nEXT" + first[4:]
        return first or self.pump_type


def _valid_id(text: str) -> bool:
    return bool(text) and text.lower() not in ("not known", "unknown", "none") \
        and any(c.isalnum() for c in text)


class NextPump:
    """The pump behind a link: identity, scaling and one telemetry snapshot."""

    def __init__(self, link: NextLink):
        self.link = link
        self.fsv: dict[str, float] = {}
        self.run_speed = 0.0

    def pump_type(self, attempts: int = 2) -> str:
        """The type string; raises NotANextPump for any other Edwards product."""
        kind = words_to_text(self.link.read(REG_TYPE, 4, attempts=attempts))
        if not kind.upper().startswith("NEXT"):
            raise NotANextPump(f"type {kind!r} is not a nEXT pump")
        return kind

    def identify(self) -> PumpIdentity:
        kind = self.pump_type()
        r = self.link.read
        sw = ", ".join(t for t in (words_to_text(r(REG_SOFTWARE_NO, 8)),
                                   words_to_text(r(REG_SOFTWARE_BUILD, 15))) if t)
        return PumpIdentity(
            pump_type=kind,
            application=words_to_text(r(REG_APPLICATION, 15)),
            part_number=words_to_text(r(REG_PART_NO, 8)),
            serial=words_to_text(r(REG_PUMP_SERIAL, 7)),
            drive_serial=words_to_text(r(REG_DRIVE_SERIAL, 7)),
            software=sw,
        )

    def load_scaling(self) -> None:
        f, v, i, t, a = self.link.read(REG_FSV, 5)
        if not (f and v and i and t):
            raise ProtocolError(f"implausible full-scale values {(f, v, i, t)}")
        self.fsv = {"F": float(f), "V": float(v), "I": float(i), "T": float(t),
                    "A": float(a), "P": float(v * i)}
        self.run_speed = self._scale(self.link.read(REG_RUN_SPEED, 1)[0], "F") or float(f)

    def _scale(self, raw: int, kind: str) -> float:
        if kind == "T":
            raw = to_int16(raw)
        return raw / 32768.0 * self.fsv[kind]

    def snapshot(self) -> dict:
        """Status words and scaled telemetry: three register blocks, one instant."""
        s = self._scale
        st = self.link.read(REG_STATUS, 5)
        t = self.link.read(REG_TELEMETRY, 16)
        temps = self.link.read(REG_TEMPERATURES, 2)
        rotor = s(t[0xB], "F")
        return {
            "status01": st[0], "status02": st[1], "warning": st[2],
            "latched_fault": st[3], "fault": st[4],
            "speed_setpoint": s(t[0x0], "F"),
            "rotor_speed": rotor,
            "speed_percent": 100.0 * rotor / self.run_speed if self.run_speed else math.nan,
            "motor_current": s(t[0x4], "I"),
            "supply_voltage": s(t[0x5], "V"),
            "motor_power": s(t[0x6], "P"),
            "motor_temperature": s(t[0x7], "T"),
            "heatsink_temperature": s(t[0x8], "T"),
            "controller_temperature": s(t[0x9], "T"),
            "supply_current": s(t[0xC], "I"),
            "supply_power": s(t[0xE], "P"),
            "pump_temperature": s(temps[0], "T"),
            "rotor_temperature": s(temps[1], "T"),
        }

    def counters(self) -> dict:
        w = self.link.read(REG_COUNTERS, 4)
        return {"run_hours": ((w[0] << 16) | w[1]) / 3600.0, "start_stop_cycles": float(w[2])}


def run_state(snap: dict) -> str:
    """One word for the pump's state from status 01 (at full speed the pump also sets
    'accelerating', so 'at speed' wins)."""
    s1 = snap["status01"]
    if s1 & ST_STANDBY:
        return "standby"
    if s1 & ST_NORMAL:
        return "at speed"
    if s1 & ST_DECELERATING:
        return "decelerating"
    if s1 & ST_ACCELERATING:
        return "accelerating"
    if snap["rotor_speed"] < 1.0 and snap["speed_setpoint"] < 1.0:
        return "stopped"
    return "running"


# --- opening a candidate ------------------------------------------------------------ #
def _open_serial(port: str, timeout: float = READ_TIMEOUT_S):
    extra = {"exclusive": True} if os.name == "posix" else {}
    return serial.Serial(port, BAUD, bytesize=serial.EIGHTBITS, parity=serial.PARITY_EVEN,
                         stopbits=serial.STOPBITS_ONE, timeout=timeout, write_timeout=timeout,
                         **extra)


def usb_path(dev) -> str:
    """A USB device's physical position, 'bus-port.port' ('3-3', '1-1.4'): stable while
    it stays in the same socket, and the same text Linux uses in sysfs."""
    ports = getattr(dev, "port_numbers", None)
    if ports:
        return f"{dev.bus}-{'.'.join(str(p) for p in ports)}"
    return f"{dev.bus}-a{dev.address}"


def _find_usb(path: str):
    for dev in usb_core.find(find_all=True, idVendor=VID_EDWARDS):
        if usb_path(dev) == path:
            return dev
    return None


def open_transport(kind: str, where: str):
    """An open transport to the bridge at ``where`` (a port name, or a USB path)."""
    if kind == "serial":
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial is not installed")
        return SerialTransport(_open_serial(where))
    if not HAVE_USB:
        raise RuntimeError("pyusb is not installed")
    dev = _find_usb(where)
    if dev is None:
        raise OSError(f"no Edwards USB device at {where}")
    return UsbTransport(dev)


# =================================================================================== #
#  Discovery
# =================================================================================== #
@dataclass(frozen=True)
class Candidate:
    """A place a pump may be: an Edwards serial port or an unclaimed Edwards USB device."""
    kind: str                       # "serial" | "usb"
    where: str                      # "COM5", "/dev/ttyUSB0" | "3-3"
    pid: int = 0

    @property
    def key(self) -> str:
        """The arbiter key: the port name, or 'usb:<path>'."""
        return self.where if self.kind == "serial" else f"usb:{self.where}"


@dataclass
class PumpInfo:
    """What a probe learned: enough to build the device."""
    candidate: Candidate
    slave: int
    identity: PumpIdentity


@dataclass
class _Verdict:
    kind: str                       # "pump" | "foreign" | "silent" | "denied" | "busy"
    info: Optional[PumpInfo] = None
    retry_at: float = math.inf      # monotonic time a non-pump verdict expires
    detail: str = ""


def _location_path(location) -> str:
    """The USB path in a pyserial location ('3-3:1.0' -> '3-3'); '' when absent."""
    if not location or ":" not in str(location):
        return ""
    return str(location).split(":", 1)[0]


def _is_edwards_port(p) -> bool:
    if getattr(p, "vid", None) == VID_EDWARDS:
        return True
    hwid = str(getattr(p, "hwid", "") or "").upper()
    return f"VID:PID={VID_EDWARDS:04X}:" in hwid or f"VID_{VID_EDWARDS:04X}" in hwid


def serial_candidates(ports) -> list[Candidate]:
    return [Candidate("serial", p.device, getattr(p, "pid", None) or 0)
            for p in ports if _is_edwards_port(p)]


def _driver_bound(dev, path: str) -> bool:
    """True when an OS driver owns the bridge (it then has a tty: use that)."""
    if sys.platform.startswith("linux"):
        return os.path.exists(f"/sys/bus/usb/devices/{path}:1.0/driver")
    try:
        return bool(dev.is_kernel_driver_active(0))
    except Exception:  # noqa: BLE001  # silent-ok: not implemented on this OS / no access: assume unbound and let the probe decide
        return False


_usb_backend_warned = False


def usb_candidates(skip_paths=()) -> list[Candidate]:
    """Edwards USB devices no OS driver owns. Empty on Windows (the vendor's COM-port
    driver is the way in there) and when pyusb or a libusb backend is missing."""
    global _usb_backend_warned
    if not HAVE_USB or sys.platform == "win32":
        return []
    try:
        devices = list(usb_core.find(find_all=True, idVendor=VID_EDWARDS))
    except Exception as exc:  # noqa: BLE001 — no libusb backend: the serial path still works
        if not _usb_backend_warned:
            _usb_backend_warned = True
            log.warning("edwards_next: raw USB unavailable (%s); only serial-port "
                        "pumps can be found", exc)
        return []
    out = []
    for dev in devices:
        path = usb_path(dev)
        if path in skip_paths or _driver_bound(dev, path):
            continue
        out.append(Candidate("usb", path, int(getattr(dev, "idProduct", 0) or 0)))
    return out


def windows_driverless_devices() -> list:
    """Present USB devices of Edwards' vendor id that Windows reports with a problem
    code, as ``(instance id, code)`` — 28 is "no driver installed". Windows only
    (SetupAPI + CfgMgr32 via ctypes); ``[]`` elsewhere or when the API is missing."""
    if sys.platform != "win32":
        return []
    return _setupapi_problems(VID_EDWARDS)


def _setupapi_problems(vid: int) -> list:
    import ctypes
    from ctypes import wintypes
    windll = getattr(ctypes, "windll", None)
    if windll is None:                                     # not a Windows interpreter
        return []
    setupapi, cfgmgr = windll.setupapi, windll.cfgmgr32

    class DevInfo(ctypes.Structure):                       # SP_DEVINFO_DATA
        _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", ctypes.c_byte * 16),
                    ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]

    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                              ctypes.c_void_p, wintypes.DWORD]
    setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.c_void_p]
    setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                                     wintypes.LPWSTR, wintypes.DWORD,
                                                     ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    cfgmgr.CM_Get_DevNode_Status.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                             wintypes.DWORD, wintypes.ULONG]
    digcf_present, digcf_allclasses = 0x2, 0x4
    hdev = setupapi.SetupDiGetClassDevsW(None, "USB", None, digcf_present | digcf_allclasses)
    if not hdev or hdev == ctypes.c_void_p(-1).value:
        return []
    out = []
    try:
        info = DevInfo()
        info.cbSize = ctypes.sizeof(DevInfo)
        buf = ctypes.create_unicode_buffer(512)
        want = f"VID_{vid:04X}"
        i = 0
        while setupapi.SetupDiEnumDeviceInfo(hdev, i, ctypes.byref(info)):
            i += 1
            if not setupapi.SetupDiGetDeviceInstanceIdW(hdev, ctypes.byref(info), buf,
                                                         512, None):
                continue
            iid = buf.value
            if want not in iid.upper():
                continue
            status, problem = wintypes.ULONG(0), wintypes.ULONG(0)
            if cfgmgr.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem),
                                            info.DevInst, 0) == 0 and problem.value:
                out.append((iid, int(problem.value)))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return out


def check_windows_drivers(now: "float | None" = None) -> list:
    """Windows: every PNP_CHECK_S, report (once per device) an attached Edwards USB
    device that has no working driver, with what to install; and once when it is
    resolved or unplugged. Returns the devices currently in that state."""
    global _pnp_next
    if sys.platform != "win32":
        return []
    now = time.monotonic() if now is None else now
    if now < _pnp_next:
        return [(iid, 0) for iid in sorted(_pnp_warned)]
    _pnp_next = now + PNP_CHECK_S
    try:
        problems = windows_driverless_devices()
    except Exception as exc:  # noqa: BLE001  # silent-ok: a diagnostic must never break discovery; it is retried every PNP_CHECK_S and logged at debug
        log.debug("edwards_next: Windows driver check failed: %s", exc)
        return []
    current = {iid for iid, _code in problems}
    for iid, code in problems:
        if iid not in _pnp_warned:
            _pnp_warned.add(iid)
            log.warning("edwards_next: %s is attached but %s (Windows problem code %d: %s). %s",
                        iid, "has no working driver", code,
                        PNP_PROBLEMS.get(code, "see Device Manager"), DRIVER_HINT)
    for iid in [i for i in _pnp_warned if i not in current]:
        _pnp_warned.discard(iid)
        log.info("edwards_next: %s now has a driver, or was unplugged", iid)
    return list(problems)


def probe(cand: Candidate) -> _Verdict:
    """Identify the pump at ``cand``: open, find the slave (1-3) answering a nEXT type
    string, read its identity, *close*. Never holds the port past the call."""
    try:
        transport = open_transport(cand.kind, cand.where)
    except PermissionError as exc:
        return _Verdict("denied", detail=str(exc))
    except TransportBusy as exc:
        return _Verdict("busy", detail=str(exc))
    except Exception as exc:  # noqa: BLE001  # silent-ok: an unopenable candidate is retried after SILENT_RETRY_S
        if port_busy(exc):     # pyserial's Windows "Access is denied" is no PermissionError
            return _Verdict("denied", detail=str(exc))
        return _Verdict("silent", detail=f"open failed: {exc}")
    try:
        time.sleep(0.05)                                  # the bridge settles after open
        for i, slave in enumerate(SLAVES):
            pump = NextPump(NextLink(transport, slave, timeout=PROBE_TIMEOUT_S))
            try:
                pump.pump_type(attempts=2 if i == 0 else 1)   # 2: the first frame after open may be lost
            except NotANextPump as exc:
                return _Verdict("foreign", detail=str(exc))
            except ModbusError as exc:                    # answers, but has no nEXT type field
                return _Verdict("foreign", detail=str(exc))
            except ProtocolError:
                continue                                  # nobody at this slave id
            identity = pump.identify()
            return _Verdict("pump", PumpInfo(cand, slave, identity))
        return _Verdict("silent", detail="no answer from slave 1-3 (pump unpowered?)")
    except Exception as exc:  # noqa: BLE001  # silent-ok: a failure mid-probe is retried after SILENT_RETRY_S
        return _Verdict("silent", detail=f"probe failed: {exc}")
    finally:
        transport.close()


# =================================================================================== #
#  Device
# =================================================================================== #
def _float(id_, name, unit=""):
    return Source(id=id_, name=name, unit=unit, modality=Modality.SCALAR, dtype="float")


def _flag(id_, name):
    return Source(id=id_, name=name, modality=Modality.STATUS, dtype="bool")


SOURCES = (
    _float("rotor_speed", "Rotor speed", "Hz"),
    _float("speed_percent", "Speed", "%"),
    _float("speed_setpoint", "Speed setpoint", "Hz"),
    _float("motor_power", "Motor power", "W"),
    _float("motor_current", "Motor current", "A"),
    _float("supply_voltage", "Supply voltage", "V"),
    _float("supply_current", "Supply current", "A"),
    _float("supply_power", "Supply power", "W"),
    _float("motor_temperature", "Motor temperature", "°C"),
    _float("controller_temperature", "Controller temperature", "°C"),
    _float("heatsink_temperature", "Heatsink temperature", "°C"),
    _float("pump_temperature", "Pump body temperature", "°C"),
    _float("rotor_temperature", "Rotor temperature", "°C"),
    _flag("at_speed", "At normal speed"),
    _flag("accelerating", "Accelerating"),
    _flag("decelerating", "Decelerating"),
    _flag("standby", "Standby"),
    _flag("fault", "Fault active"),
    _flag("warning", "Warning active"),
    _float("fault_code", "Fault register"),
    _float("latched_fault_code", "Latched fault register"),
    _float("warning_code", "Warning register"),
    _float("run_hours", "Pump run time", "h"),
    _float("start_stop_cycles", "Start/stop cycles"),
)

_FLAG_BITS = {"at_speed": ST_NORMAL, "accelerating": ST_ACCELERATING,
              "decelerating": ST_DECELERATING, "standby": ST_STANDBY}
_CODES = {"fault_code": "fault", "latched_fault_code": "latched_fault", "warning_code": "warning"}


class EdwardsNextDevice(BaseDevice):
    """An Edwards nEXT turbo as read-only sources, plus tags for its faults, warnings
    and run-state changes."""

    driver = "edwards_next"
    instrument_serial = "hardware_id"
    discoverable = True
    reconnectable = True            # a physical link: the supervisor reopens it
    reconnect_backoff = 5.0         # never poll a silent (unpowered) controller fast

    _cache: dict = {}               # candidate key -> _Verdict
    _active_ports = PORTS_IN_USE    # shared across all serial drivers (arbiter)
    _cls_lock = SERIAL_LOCK
    _warned: set = set()            # candidate keys already warned about (access)

    def __init__(self, info: PumpInfo):
        self._candidate = info.candidate
        self._slave = info.slave
        self._identity = info.identity
        ident = info.identity
        hw = ident.hardware_id
        super().__init__(
            instance_id=f"edwards_next:{info.candidate.key}",
            name=f"Edwards {ident.short_model}",
            interface=Interface(kind="modbus_rtu", params={
                "transport": info.candidate.kind, "port": info.candidate.where,
                "baud": BAUD, "parity": "E", "slave": info.slave}),
            sources=SOURCES,
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=2.0, default_hz=1.0,
                             min_hz=0.1, max_hz=4.0),
            primary_source="rotor_speed",
            hardware_id=f"EDWARDS-NEXT:{hw}" if hw else None,
            model=ident.application or ident.pump_type,
            manufacturer="Edwards",
        )
        self._firmware = ident.software or None
        self._port_claim = PortClaim(info.candidate.key)   # held while connected (arbiter)
        self._transport = None
        self._pump: Optional[NextPump] = None
        self._snap: Optional[dict] = None
        self._snap_at = -math.inf
        self._snap_status = 1               # status of the last refresh (0 good)
        self._counters: dict = {}
        self._counters_at = -math.inf
        self._prev: Optional[dict] = None   # last snapshot, for tag transitions
        self._state_tagged: Optional[str] = None
        self._state_seen: tuple = ("", 0)   # (state, consecutive snapshots)

    @classmethod
    def port_only_id(cls, hardware_id: str) -> bool:
        """A pump that reports a serial number has an ``EDWARDS-NEXT:`` id; any other
        goes by its instance id, the serial port or USB path it was found at."""
        return not hardware_id.startswith("EDWARDS-NEXT:") or "#" in hardware_id

    # -- discovery -----------------------------------------------------------------
    @classmethod
    def discover(cls) -> list[Device]:
        check_windows_drivers()                           # a driverless pump: say why
        ports = discovery_ports() if HAVE_SERIAL else []
        cands = serial_candidates(ports)
        tty_paths = {_location_path(getattr(p, "location", None)) for p in ports
                     if _is_edwards_port(p)} - {""}
        cands += usb_candidates(skip_paths=tty_paths)
        present = {c.key: c for c in cands}
        now = time.monotonic()
        with cls._cls_lock:
            for key in [k for k in cls._cache if k not in present]:
                del cls._cache[key]                       # unplugged: forget the verdict
            due = [c for k, c in present.items()
                   if k not in cls._active_ports
                   and (k not in cls._cache or now >= cls._cache[k].retry_at)]
        for cand in due:                                  # slow work outside the lock,
            ran, verdict = probe_claimed(                 # under a claim (serial_arbiter)
                cand.key, lambda _key, c=cand: probe(c), who="edwards_next",
                sure=lambda v: v.info is not None)        # the pump names its type: nEXT
            if ran and verdict is not None:               # not run: a device took it meanwhile
                cls._remember(cand, verdict)
        with cls._cls_lock:
            infos = [v.info for k, v in cls._cache.items()
                     if v.kind == "pump" and v.info is not None and k not in cls._active_ports]
        return [cls(info) for info in infos]

    @classmethod
    def _remember(cls, cand: Candidate, verdict: _Verdict) -> None:
        retry = {"silent": SILENT_RETRY_S, "denied": DENIED_RETRY_S, "busy": BUSY_RETRY_S}
        if verdict.kind in retry:
            verdict.retry_at = time.monotonic() + retry[verdict.kind]
        if verdict.kind == "denied" and cand.key not in cls._warned:
            cls._warned.add(cand.key)
            log.warning("edwards_next: an Edwards USB device at %s cannot be opened: %s",
                        cand.where, verdict.detail)
        elif verdict.kind == "pump" and verdict.info is not None:
            cls._warned.discard(cand.key)
            ident = verdict.info.identity
            log.info("edwards_next: %s S/N %s at %s (slave %d)",
                     ident.application or ident.pump_type, ident.serial or "?",
                     cand.key, verdict.info.slave)
        with cls._cls_lock:
            cls._cache[cand.key] = verdict

    # -- lifecycle -------------------------------------------------------------------
    def _connect(self) -> None:
        key = self._candidate.key
        # claim before opening: waits for a discovery probe in flight (PortBusy after
        # CONNECT_CLAIM_WAIT_S); kept while connected, released if the connect fails
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        try:
            transport = open_transport(self._candidate.kind, self._candidate.where)
        except Exception:
            self._port_claim.release()
            raise
        try:
            pump = NextPump(NextLink(transport, self._slave))
            ident = pump.identify()
            expected = self._identity.hardware_id
            if expected and ident.hardware_id != expected:
                raise WrongPumpError(f"{self._candidate.where} now answers as pump "
                                     f"{ident.hardware_id or '?'}, not {expected}")
            pump.load_scaling()
        except Exception:
            transport.close()
            self._port_claim.release()
            raise
        self._transport, self._pump = transport, pump
        self._firmware = ident.software or self._firmware
        self._snap, self._snap_at, self._prev = None, -math.inf, None
        self._counters_at = -math.inf
        with type(self)._cls_lock:
            type(self)._cache.pop(key, None)              # we hold it now

    def _disconnect(self) -> None:
        self._drop_link(None)
        self._port_claim.release()

    def _drop_link(self, msg: Optional[str]) -> None:
        """Close the link (after a transport failure the supervisor reopens it)."""
        if msg is not None:
            self._last_error = msg
            log.warning("%s: link dropped: %s", self._instance_id, msg)
        transport, self._transport, self._pump = self._transport, None, None
        if transport is not None:
            transport.close()

    def _link_healthy(self) -> Optional[bool]:
        return self._pump is not None

    def _port_present(self) -> bool:
        cand = self._candidate
        try:
            if cand.kind == "serial":
                return HAVE_SERIAL and cand.where in {p.device for p in discovery_ports()}
            return HAVE_USB and _find_usb(cand.where) is not None
        except Exception:  # noqa: BLE001  # silent-ok: an enumeration hiccup must not stall the reconnect; assume present
            return True

    def check(self) -> CheckResult:
        """Report the live pump, or connect once to identify it (then let go)."""
        n = len(self._sources)
        with self._guard():
            if self._pump is not None:
                snap = self._snap or {}
                state = run_state(snap) if snap else "connected"
                return CheckResult(True, f"{self._identity.short_model} S/N "
                                         f"{self._identity.serial or '?'} · {state} · {n} sources", n)
            try:
                self._connect()
            except Exception as exc:  # noqa: BLE001  # silent-ok: the failure IS the result, shown in the config GUI
                return CheckResult(False, f"Connection failed: {exc}")
            try:
                return CheckResult(True, f"{self._identity.short_model} S/N "
                                         f"{self._identity.serial or '?'} answers · {n} sources", n)
            finally:
                self._disconnect()

    # -- data plane ------------------------------------------------------------------
    def _refresh(self) -> None:
        """One snapshot per poll cycle (re-read at most every half period); the io lock
        is held by the caller. A Modbus exception keeps the link; anything else drops it."""
        now = time.monotonic()
        if now - self._snap_at < 0.5 / max(self._rate_hz or 1.0, 1e-3):
            return
        self._snap_at = now
        pump = self._pump
        if pump is None:
            self._snap, self._snap_status = None, 1
            return
        try:
            snap = pump.snapshot()
            if now - self._counters_at >= COUNTER_REFRESH_S:
                self._counters = pump.counters()
                self._counters_at = now
        except ModbusError as exc:                        # the pump refused: it is there
            self._last_error = str(exc)
            self._snap, self._snap_status = None, 2
            return
        except Exception as exc:  # noqa: BLE001 — silence/garbage/unplugged: link down
            self._drop_link(f"{type(exc).__name__}: {exc}")
            self._snap, self._snap_status = None, 1
            return
        snap.update(self._counters)
        if self._last_error is not None and self._last_error.startswith("Modbus exception"):
            self._last_error = None
        self._tag_changes(snap)
        self._snap, self._snap_status = snap, 0

    def _read(self, source: Source):
        self._refresh()
        snap = self._snap
        if snap is None:
            return math.nan, self._snap_status or 1
        sid = source.id
        if sid in _FLAG_BITS:
            return float(bool(snap["status01"] & _FLAG_BITS[sid])), 0
        if sid == "fault":
            return float(snap["fault"] != 0), 0
        if sid == "warning":
            return float(snap["warning"] != 0), 0
        if sid in _CODES:
            return float(snap[_CODES[sid]]), 0
        value = snap.get(sid)
        if value is None or not math.isfinite(value):
            return math.nan, 1
        return float(value), 0

    # -- tags --------------------------------------------------------------------------
    def _tag_changes(self, snap: dict) -> None:
        """Faults and warnings tag as they appear and clear; a run-state change tags once
        it has held for two snapshots. The first snapshot after a connect is the
        baseline (a fault already present then is visible on the 'fault' source)."""
        prev, self._prev = self._prev, snap
        state = run_state(snap)
        seen, count = self._state_seen
        self._state_seen = (state, count + 1 if state == seen else 1)
        if prev is None:
            self._state_tagged = state
            return
        for word, table, sev, kind in (("fault", FAULT_BITS, "critical", "alarm"),
                                       ("warning", WARNING_BITS, "warn", "warning")):
            new = snap[word] & ~prev[word]
            gone = prev[word] & ~snap[word]
            for label in decode_bits(new, table):
                self._tag(kind, sev, f"Turbo {word}: {label}", {word: snap[word]})
            if gone:
                self._tag(kind, "info", f"Turbo {word} cleared: "
                          f"{', '.join(decode_bits(gone, table))}", {word: snap[word]})
        if self._state_seen[1] >= 2 and state != self._state_tagged:
            self._state_tagged = state
            self._tag("turbo-state", "info", f"Turbo {state}",
                      {"rotor_speed_hz": round(snap["rotor_speed"], 1),
                       "status01": snap["status01"]})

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


__all__ = ["EdwardsNextDevice", "NextLink", "NextPump", "PumpIdentity", "SerialTransport",
           "UsbTransport", "probe", "serial_candidates", "usb_candidates"]
