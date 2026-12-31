"""Pfeiffer Vacuum TPG 256 A (MaxiGauge) — the first real-hardware driver.

A 6-channel vacuum gauge controller on an RS-232 serial line. Protocol per the
operating manual (BG 805 186 BE): 8N1, no handshake.

    HOST → device :  "<MNEMONIC>[params]<CR><LF>"
    device → HOST :  <ACK><CR><LF>   (or <NAK> on error)
    HOST → device :  <ENQ>
    device → HOST :  "<data><CR><LF>"

Production notes
  - **Discovery is cached & non-blocking-ish**: each serial port is probed at
    most once, under a claim in the shared serial arbiter and never while anyone
    holds it; known verdicts are reused, so the 2 s discovery loop doesn't re-poke
    ports or stall. A port that was busy is no verdict: it is probed again next pass.
  - **One serial line, many accessors**: the poll loop reads and sink writes can
    interleave, so every exchange is guarded by a per-device lock.
  - **Self-healing**: a dropped link (USB yanked) yields NaN gaps and is
    transparently reopened (throttled) when the port returns.
  - **Gauges come and go**: the controller is asked every ``IDENT_INTERVAL_S`` what is
    plugged in, and a gauge added while the device runs gets its channel. A channel
    never goes away (``_before_cycle``). The unit set at the controller is followed the
    same way, by converting.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Optional, Sequence

from ..core import units
from ..core.base import BaseDevice
from ..core.identity import usb_serial_is_own
from ..core.reading import (STATUS_FAILED, STATUS_IDENT_ERROR, STATUS_INVALID,
                            STATUS_NO_SENSOR, STATUS_OK, STATUS_OVERRANGE,
                            STATUS_SENSOR_ERROR, STATUS_SENSOR_OFF, STATUS_UNDERRANGE)
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import (TruncatedLine, port_busy, posix_exclusive_kwargs,
                                   read_line)
from .uncertainty_specs import gauge_uncertainty
from ..core.device import (
    Interface,
    Modality,
    RateControl,
    RateMode,
    Sink,
    SinkKind,
    Source,
)

try:
    import serial
    import serial.tools.list_ports
    HAVE_SERIAL = True
except Exception:  # pragma: no cover
    serial = None
    HAVE_SERIAL = False

log = logging.getLogger(__name__)

# --- control characters ----------------------------------------------------- #
ETX = b"\x03"
CR = b"\x0d"
LF = b"\x0a"
ENQ = b"\x05"
ACK = b"\x06"
NAK = b"\x15"

# 9600 is the firmware default; 19200 is the other common field setting.
PROBE_BAUDRATES: tuple[int, ...] = (9600, 19200)

UNIT_TEXT = {0: "mbar", 1: "Torr", 2: "Pa"}

GAUGE_TYPES = {
    "TPR": "Pirani", "PCR": "Pirani/Capa", "TPR/PCR": "Pirani/Capa",
    "IKR": "Cold cathode", "IKR9": "Cold cathode", "IKR11": "Cold cathode",
    "PKR": "FullRange CC", "APR": "Linear", "CMR": "Capacitance",
    "ACR": "Capacitance", "APR/CMR": "Linear", "IMR": "Pirani/High-p",
    "PBR": "FullRange BA",
}
UNIDENTIFIED = "Unidentified"      # plugged in, its type not (yet) recognised (noIdent)

# How often a connected controller is asked which gauges are plugged in.
IDENT_INTERVAL_S = 5.0

# Gauge families whose emission can actually be switched on/off (SEN).
SWITCHABLE = ("IKR", "PKR", "PBR", "IMR")

# PRx reply status (manual BG 805 186 BE p.87) -> the shared Reading.status
# vocabulary, so a display can say "Underrange" instead of a blank. 0 (a
# measurement) maps to itself; a status this table lacks is STATUS_INVALID.
PR_STATUS = {
    1: STATUS_UNDERRANGE, 2: STATUS_OVERRANGE, 3: STATUS_SENSOR_ERROR,
    4: STATUS_SENSOR_OFF, 5: STATUS_NO_SENSOR, 6: STATUS_IDENT_ERROR,
}


class ProtocolError(Exception):
    pass


@dataclass
class GaugeInfo:
    channel: int
    ident: str
    present: bool
    label: str
    switchable: bool = False


@dataclass
class ProbeResult:
    port: str
    baud: int
    gauges: list           # list[GaugeInfo]
    unit: str = "mbar"
    firmware: str = ""
    states: list = field(default_factory=list)   # on/off per channel (0/1/2)
    serial: str = ""       # USB serial number (port-independent identity; every port
    #                        of a multi-port adapter reports the adapter's)
    usb_interface: str = ""  # USB interface of the port ('' when unknown): tells
    #                          the ports of a multi-port adapter apart (_hardware_ident)


# --------------------------------------------------------------------------- #
#  Low-level serial link
# --------------------------------------------------------------------------- #
class _Link:
    """Wraps an open ``serial.Serial`` with the MaxiGauge request/response cycle."""

    def __init__(self, ser, port: str, baud: int):
        self.ser = ser
        self.port = port
        self.baud = baud

    def _send(self, mnemonic: str) -> None:
        try:
            self.ser.reset_input_buffer()
        except Exception:
            pass
        self.ser.write(mnemonic.encode("ascii") + CR + LF)
        self.ser.flush()
        try:
            resp = read_line(self.ser, LF)
        except TruncatedLine as exc:       # cut by the read timeout: no complete ACK/NAK
            raise ProtocolError(f"truncated reply to {mnemonic!r}: {exc.fragment!r}") from exc
        # strip stray CR/LF/NUL the line may carry from a prior partial exchange
        resp = resp.lstrip(b"\r\n\x00")
        if not resp:
            raise ProtocolError(f"no response to {mnemonic!r}")
        if resp[:1] == ACK:
            return
        if resp[:1] == NAK:
            raise ProtocolError(f"NAK on {mnemonic!r}")
        raise ProtocolError(f"unexpected reply to {mnemonic!r}: {resp!r}")

    def _enquire(self) -> str:
        self.ser.write(ENQ)
        self.ser.flush()
        try:
            line = read_line(self.ser, LF)
        except TruncatedLine as exc:       # '0,1.2345E-0' must never parse as a reading
            raise ProtocolError(f"truncated data line after ENQ: {exc.fragment!r}") from exc
        if not line:
            raise ProtocolError("no data after ENQ")
        return line.decode("ascii", "replace").strip("\r\n \t")

    def query(self, mnemonic: str) -> str:
        self._send(mnemonic)
        return self._enquire()

    def read_pressure(self, channel: int, attempts: int = 3) -> tuple[int, float]:
        """Read one channel, retrying transient serial-framing glitches (a NAK, silence, a
        truncated line, an unparseable reply); ``ProtocolError`` once all attempts fail."""
        last = None
        for _ in range(attempts):
            try:
                parts = self.query(f"PR{channel}").split(",")
                status = int(parts[0].strip())
                value = float(parts[1].strip()) if len(parts) > 1 else math.nan
                return status, value
            except (ProtocolError, ValueError, IndexError) as exc:
                last = exc
                try:
                    self.ser.reset_input_buffer()
                except Exception:
                    pass
                time.sleep(0.03)
        raise ProtocolError(f"PR{channel} failed after {attempts}: {last}")

    def read_identification(self) -> list[str]:
        return [t.strip() for t in self.query("TID").split(",")]

    def query_unit(self) -> str:
        """The unit the controller sends pressures in; ``ProtocolError`` without a clear
        answer."""
        reply = self.query("UNI").strip()
        try:
            return UNIT_TEXT[int(reply)]
        except (ValueError, KeyError) as exc:
            raise ProtocolError(f"unexpected reply to 'UNI': {reply!r}") from exc

    def read_unit(self) -> str:
        try:
            return self.query_unit()
        except Exception:
            return "mbar"

    def read_firmware(self) -> str:
        try:
            return self.query("PNR")
        except Exception:
            return ""

    def query_states(self) -> list[int]:
        """On/off per channel (SEN: 0 cannot be switched, 1 off, 2 on); ``ProtocolError``
        without a clear answer."""
        reply = self.query("SEN")
        try:
            states = [int(x) for x in reply.split(",")]
        except ValueError as exc:
            raise ProtocolError(f"unexpected reply to 'SEN': {reply!r}") from exc
        if len(states) != 6:
            raise ProtocolError(f"unexpected reply to 'SEN': {reply!r}")
        return states

    def read_states(self) -> list[int]:
        try:
            return self.query_states()
        except Exception:
            return []

    def set_sensor(self, channel: int, on: bool) -> None:
        """Switch one gauge on/off via SEN (others = 0 / no change)."""
        params = ["0"] * 6
        params[channel - 1] = "2" if on else "1"
        self._send("SEN," + ",".join(params))
        self._enquire()       # consume the returned status line

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass


def _open_serial(port: str, baud: int, timeout: float = 0.6):
    return serial.Serial(
        port, baud, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE, timeout=timeout, write_timeout=timeout,
        **posix_exclusive_kwargs())


def _gauges_from_idents(idents: Sequence[str]) -> list:
    gauges = []
    for i, ident in enumerate(idents[:6], start=1):
        norm = ident.strip()
        low = norm.lower().replace(" ", "")
        if low.startswith("nosensor") or low in ("", "nosen"):
            gauges.append(GaugeInfo(i, norm, False, "—"))
        elif low.startswith("noident"):
            gauges.append(GaugeInfo(i, norm, True, UNIDENTIFIED))
        else:
            label = GAUGE_TYPES.get(norm.upper(), norm)
            switch = any(norm.upper().startswith(s) for s in SWITCHABLE)
            gauges.append(GaugeInfo(i, norm, True, label, switch))
    return gauges


def _usb_interface(location) -> str:
    """The USB interface number in a pyserial port location ('1-1.2:1.1' on Linux,
    '1-1.2:x.1' on Windows: '1'); '' when the location names none."""
    if not location or ":" not in location:
        return ""
    return location.rsplit(":", 1)[1].split(".")[-1]


def _hardware_ident(probe: ProbeResult) -> str:
    """The instrument part of the hardware id: the USB serial, else the port. Every
    port of a multi-port adapter (FT2232/FT4232 on Linux) reports the adapter's
    serial, so a port on a non-zero USB interface adds ':if<n>'; interface 0 and a
    port without one keep the plain serial, the id earlier versions built."""
    if not probe.serial:
        return probe.port
    if probe.usb_interface in ("", "0"):
        return probe.serial
    return f"{probe.serial}:if{probe.usb_interface}"


def list_ports() -> list[str]:
    if not HAVE_SERIAL:
        return []
    return [p.device for p in serial.tools.list_ports.comports()]


def probe_port(port: str, baudrates=PROBE_BAUDRATES) -> Optional[ProbeResult]:
    """Identify a TPG 256 A on a port; opens, identifies and *closes* (no hold).
    None when it is not one, or cannot be opened at all; an open that fails because
    the port is busy (``port_busy``) raises instead, so discovery caches no verdict."""
    for baud in baudrates:
        try:
            ser = _open_serial(port, baud)
        except Exception as exc:
            if port_busy(exc):
                raise         # held by someone else: no verdict, try again next pass
            return None       # cannot open at all → give up on this port
        try:
            time.sleep(0.15)        # let the port + FTDI latency settle after open
            # A present device may be slow to answer the first exchange (notably
            # on Windows right after open), so retry rather than bail on silence.
            for _ in range(4):
                ser.write(ETX)
                ser.flush()
                time.sleep(0.05)
                ser.reset_input_buffer()
                ser.write(b"TID" + CR + LF)
                ser.flush()
                resp = ser.read_until(expected=LF).lstrip(b"\r\n\x00")
                if resp[:1] == ACK:
                    ser.write(ENQ)
                    ser.flush()
                    data = ser.read_until(expected=LF).decode("ascii", "replace").strip()
                    tokens = data.split(",")
                    if len(tokens) == 6:    # six channels ⇒ a MaxiGauge
                        link = _Link(ser, port, baud)
                        res = ProbeResult(port, baud, _gauges_from_idents(tokens),
                                          link.read_unit(), link.read_firmware(),
                                          link.read_states())
                        ser.close()
                        return res
                time.sleep(0.05)
        except Exception:
            pass
        finally:
            if ser.is_open:
                ser.close()
    return None


# --------------------------------------------------------------------------- #
#  Device
# --------------------------------------------------------------------------- #
class TPG256ADevice(BaseDevice):
    driver = "tpg256a"
    discoverable = True
    channels_follow_hardware = True

    _cache: dict = {}                # port -> ProbeResult | None
    _active_ports = PORTS_IN_USE     # SHARED across all serial drivers so a port
    _cls_lock = SERIAL_LOCK          # held by ANY driver is off-limits (arbiter)

    def __init__(self, probe: ProbeResult):
        self._probe = probe
        self._port = probe.port
        self._baud = probe.baud
        self._unit = probe.unit
        # channel -> the gauge its source stands for (replaced, never changed in place)
        self._gauges = {g.channel: g for g in probe.gauges if g.present}
        sources, sinks = self._channels(self._gauges, probe.states)
        super().__init__(
            instance_id=f"tpg:{probe.port}",
            name="TPG 256 A",
            interface=Interface(kind="rs232",
                                params={"port": probe.port, "baud": probe.baud}),
            sources=sources,
            sinks=sinks,
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=2.0,
                             default_hz=1.0, min_hz=0.1, max_hz=5.0),
            primary_source=sources[0].id if sources else None,
            hardware_id=f"TPG256A:{_hardware_ident(probe)}",
            port_identity=not usb_serial_is_own(probe.serial),
            model="Pfeiffer MaxiGauge TPG 256 A",
        )
        self._link: Optional[_Link] = None
        self._link_error: Optional[str] = None   # the last_error the link code set
        self._port_claim = PortClaim(probe.port)   # held while connected (arbiter)
        # _io_lock is provided by BaseDevice (re-entrant, platform-serialized)
        self._last_reopen = 0.0
        self._next_ident = 0.0         # monotonic time of the next look at the gauges
        self._sent_unit = probe.unit   # what the controller sends now; the channels keep
        #                                self._unit, _read converts

    def _channels(self, gauges: dict, states: Sequence[int]) -> tuple[list, list]:
        """The sources and sinks for ``gauges`` (channel -> GaugeInfo), in channel
        order: a pressure per gauge, a toggle (``states``: SEN) per switchable one."""
        fitted = [gauges[ch] for ch in sorted(gauges)]
        sources = [
            Source(id=f"ch{g.channel}", name=f"CH{g.channel} {g.label}",
                   unit=self._unit, modality=Modality.SCALAR, prefer_log=True,
                   uncertainty=gauge_uncertainty(g.label))     # gauge-type % of reading
            for g in fitted
        ]
        sinks = [
            Sink(id=f"sen{g.channel}", name=f"CH{g.channel} {g.label} on",
                 kind=SinkKind.TOGGLE,
                 value=(len(states) >= g.channel and states[g.channel - 1] >= 2))
            for g in fitted if g.switchable
        ]
        return sources, sinks

    # -- discovery -----------------------------------------------------------
    @classmethod
    def discover(cls):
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
            # sure: only a six-channel MaxiGauge acknowledges TID and names six gauges
            ran, res = probe_claimed(p, probe_port, who=cls.driver, sure=bool)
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
            self._open_link()
        except BaseException:
            self._port_claim.release()
            raise
        self._firmware = self._probe.firmware
        self._link_error = None
        self._next_ident = 0.0        # look in the first cycle: the probe may be old
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)   # we hold it now

    def _disconnect(self) -> None:
        with self._io_lock:
            if self._link is not None:
                self._link.close()
                self._link = None
        self._port_claim.release()

    def _open_link(self) -> None:
        ser = _open_serial(self._port, self._baud)
        self._link = _Link(ser, self._port, self._baud)

    def _ensure_link(self) -> bool:
        """(Re)open the link if needed, throttled — returns True if usable. Never once the
        device is being stopped: a poll cycle that outlives stop() would open the port
        again after _disconnect gave it back, and nobody would close it."""
        if self._link is not None:
            return True
        if self._stop_requested:
            return False
        now = time.monotonic()
        if now - self._last_reopen < 2.0:
            return False
        self._last_reopen = now
        try:
            self._open_link()
            return True
        except Exception as exc:
            self._set_link_error(str(exc))
            return False

    def _set_link_error(self, msg: str) -> None:
        """Show a link failure (a dropped link, a failed reopen) as last_error; the next
        good read clears it again (_read). The poll loop never sees these: _read
        returns NaN instead of raising, so it would leave them standing."""
        self._last_error = self._link_error = msg

    def _link_works(self) -> None:
        """An exchange succeeded: clear the error the link code set, if it still shows."""
        if self._link_error is not None:
            if self._last_error == self._link_error:
                self._last_error = None
            self._link_error = None

    # -- the gauges plugged in, and the unit ------------------------------------
    def _before_cycle(self) -> None:
        """Every ``IDENT_INTERVAL_S`` (and in the first cycle after a connect: the probe
        may be old) ask the controller what somebody may have changed at it: the gauges
        plugged in and the unit. An unanswered or refused question changes nothing, is
        asked again at the next look and leaves the link alone: the next pressure read
        judges it."""
        now = time.monotonic()
        if (now < self._next_ident or self._stop_requested or not self._ensure_link()
                or self._link is None):
            return
        link = self._link
        self._next_ident = now + IDENT_INTERVAL_S
        try:
            self._look_at_unit(link)
            self._look_at_gauges(link)
        except ProtocolError:
            return
        except Exception as exc:    # noqa: BLE001  # silent-ok: shown as last_error
            self._drop_link(str(exc))

    def _look_at_unit(self, link: _Link) -> None:
        """Follow the unit set at the controller (UNI): it sends bare numbers, so after a
        change from mbar to Pa every value would be 100 times too high. The channels keep
        the unit they were announced with, since charts and stored data name it, and
        _read converts. A change counts only when a second reply says the same: the line
        has no checksum."""
        unit = link.query_unit()
        self._link_works()
        if unit == self._sent_unit or link.query_unit() != unit:
            return
        log.warning("%s: the controller sends %s now (was %s); converted to %s",
                    self._instance_id, unit, self._sent_unit, self._unit)
        self._sent_unit = unit

    def _look_at_gauges(self, link: _Link) -> None:
        """Take over the gauges that are new (TID). As with the unit, a change counts only
        when a second TID says the same: a channel once made stays. Without a clear
        answer on whether a new gauge is on (SEN), it waits for the next look: a toggle
        that shows "off" for a cold cathode under high voltage is worse than a late one."""
        idents = link.read_identification()
        gauges = self._with_new(idents)
        if gauges == self._gauges or link.read_identification() != idents:
            return
        switchable = any(g.switchable for ch, g in gauges.items()
                         if g != self._gauges.get(ch))
        self._take_over(gauges, link.query_states() if switchable else [])

    def _with_new(self, idents: Sequence[str]) -> dict:
        """The device's gauges after a TID reply: a gauge on a free channel is added, one
        of another type replaces the channel's. Unplugged ("noSensor") or not recognised
        ("noIdent", also for a moment while it is plugged in) keeps the channel as it
        was, so a loose plug costs no chart its source; its readings say why there is no
        value. A reply without six channels changes nothing."""
        gauges = dict(self._gauges)
        if len(idents) != 6:
            return gauges
        for g in _gauges_from_idents(idents):
            old = gauges.get(g.channel)
            if g.present and (old is None or (g.label != UNIDENTIFIED
                                              and g.ident.upper() != old.ident.upper())):
                gauges[g.channel] = g
        return gauges

    def _take_over(self, gauges: dict, states: Sequence[int]) -> None:
        """Replace the channels with those for ``gauges`` and have the app announce them
        again. The lists are swapped whole: describe() reads them on the GUI thread.
        Toggles of gauges that did not change keep their value."""
        changed = {ch for ch, g in gauges.items() if g != self._gauges.get(ch)}
        sources, sinks = self._channels(gauges, states)
        for ch in changed:
            self.set_uncertainty(f"ch{ch}", gauge_uncertainty(gauges[ch].label))
            self.note_op_error(f"sink:sen{ch}", None)     # it was about the old gauge
        self._sink_values = {
            s.id: s.value if int(s.id[3:]) in changed else self._sink_values[s.id]
            for s in sinks}
        self._gauges, self._sources, self._sinks = gauges, sources, sinks
        if self._primary_source is None and sources:
            self._primary_source = sources[0].id
        log.info("%s: gauges now %s", self._instance_id,
                 ", ".join(s.name for s in sources))
        self._mark_sink_dirty()

    # -- data plane ----------------------------------------------------------
    def _read(self, source: Source):
        channel = int(source.id[2:])
        with self._io_lock:
            if not self._ensure_link():
                return math.nan, STATUS_FAILED
            try:
                status, value = self._link.read_pressure(channel)
            except Exception as exc:
                self._drop_link(str(exc))
                return math.nan, STATUS_FAILED
            self._link_works()
        if status == 0:
            if self._sent_unit != self._unit:
                value = units.convert(value, self._sent_unit, self._unit)
            return value, STATUS_OK
        # the gauge answered but has no value: say why (underrange, sensor off, …)
        return math.nan, PR_STATUS.get(status, STATUS_INVALID)

    def _write(self, sink: Sink, value) -> None:
        channel = int(sink.id[3:])
        with self._io_lock:
            if not self._ensure_link():
                raise RuntimeError("TPG 256 A link is down")
            self._link.set_sensor(channel, bool(value))

    def _drop_link(self, msg: str) -> None:
        self._set_link_error(msg)
        if self._link is not None:
            self._link.close()
            self._link = None
