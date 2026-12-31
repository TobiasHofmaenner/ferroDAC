"""Pfeiffer Prisma QMS 200 — quadrupole RGA (mass spectrum) over RS-232.

Same Pfeiffer ACK/ENQ framing as the TPG-256A (manual doc BG 805 204 BE), here
at 19200 baud with a CR-only terminator::

    HOST → "MNEMONIC[,param]\\r"   →   device → <ACK 0x06>
    HOST → <ENQ 0x05>             →   device → "data\\r\\n"

``CMO ,1`` switches it into ASCII/computer-control mode. The QMG command set
(clean-room from the protocol; GPL CINF/PyExpLabSys was reference only):
identify ``SQA`` (4 ⇒ QMS 200); scan setup ``MMO 0``/``MFM``/``MWI``/``MSD``/
``MST``/``MRE`` + range ``AMO``/``ARL``; start ``CRU ,2``; read ``MBH`` header
(field[3] = samples ready) then ``MDB`` per point.

Exposes the scan as a ``trace`` Source (intensity vs m/z) with scan range / speed
/ resolution as device Options. The filament / SEM / detector / SEM-HV sinks are
queued for the poll thread, which sends them between sweeps (cutting a sweep short);
a sink shows a new state only once the instrument has ACKed the command (and it was
read back), and ``write_confirmed`` waits for that ACK. The scan readout (MBH/MDB
draining) is faithful to the protocol but the exact buffering is **to be validated
on real hardware** — the m/z axis is derived from the number of points actually
returned, so it is robust to the unknown points-per-amu mapping.

NB: shares the Pfeiffer link pattern with tpg256a.py; factor a common
``_pfeiffer`` link once a third Pfeiffer driver lands.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
import warnings
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from ..core.base import BaseDevice
from ..core.identity import usb_serial_is_own
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import (TruncatedLine, port_busy, posix_exclusive_kwargs,
                                   read_line)
from ..core.reading import Reading
from ..core.device import (
    Interface,
    Modality,
    Option,
    Param,
    RateControl,
    RateMode,
    Sink,
    SinkKind,
    Source,
)
from ..core.trace import Trace

try:
    import serial
    import serial.tools.list_ports
    HAVE_SERIAL = True
except Exception:  # pragma: no cover
    serial = None
    HAVE_SERIAL = False

CR = b"\x0d"
LF = b"\x0a"
ENQ = b"\x05"
ACK = b"\x06"
NAK = b"\x15"
ETX = b"\x03"

PROBE_BAUDRATES = (19200, 9600)
ANALYZER = {0: "QMG 125", 1: "QMG 400", 4: "QMS 200"}

# speed code → seconds per amu (matches the QMG protocol speed_list)
SPEED_S_PER_AMU = {7: 0.1, 8: 0.2, 9: 0.5, 10: 1.0, 11: 2.0}

# Assumed points-per-amu for the very first sweep of a config, before the real
# density is measured from a completed sweep. The X axis is pinned to the scan
# range, so an over/under estimate just clips — it self-corrects on completion.
_DEFAULT_PPA = 32.0

# Fixed mass grid (points/amu) that completed sweeps are resampled onto before
# rolling-averaging — makes the average robust to small per-sweep length
# differences and lets a truncated sweep contribute only over its real range.
_GRID_PPA = 64

# If a sweep reports no new data for this long while still "measuring" (MBH
# running flag never reaching 1), treat it as stalled and restart — bounds the
# rare freeze to a few seconds instead of the full backstop deadline. Points
# arrive every <0.2 s even at the slowest speed, so this won't trip a healthy
# sweep; it only catches a wedged device buffer or a serial desync.
_STALL_TIMEOUT = 4.0

# How long to wait before re-polling MBH when the buffer is empty. Polling MBH
# hard during a slow sweep floods the instrument's command processor and makes
# the measurement wedge (confirmed: a slow MSD=9 sweep stalls after ~1900 polls,
# while a fast sweep that's polled only a handful of times completes cleanly).
# Backing off lets the device measure undisturbed and accumulate a batch; a fast
# sweep keeps its buffer full so this idle wait rarely triggers there.
_POLL_IDLE = 0.3

# How long write_confirmed waits for the poll thread to SEND a queued control (the
# command is then withdrawn: never sent, not applied), and then, once it is on the
# wire, for the instrument's ACK (after which the outcome is unknown).
_ACK_TIMEOUT = 15.0
_INFLIGHT_TIMEOUT = 15.0

# Sinks applied in software (no serial command): written inline, never queued.
_SOFTWARE_SINKS = ("average", "smoothing", "ref_pressure")

# Within-sweep boxcar smoothing: averages the dense raw points over a window
# (in amu). Kept well under 1 u so noise drops without blurring the peaks.
SMOOTH_AMU = {"Off": 0.0, "0.1 u": 0.1, "0.2 u": 0.2, "0.5 u": 0.5}

# Optional fixed mass-axis offset (amu) to correct a start-of-sweep lead-in,
# tuned against a known peak (e.g. water @ 18). Software-only; default 0.
OFFSET_OPTS = [(-1.0, "−1.0"), (-0.75, "−0.75"), (-0.5, "−0.5"), (-0.25, "−0.25"),
               (0.0, "0"), (0.25, "+0.25"), (0.5, "+0.5"), (0.75, "+0.75"),
               (1.0, "+1.0")]

# Display noise floor: intensities below this — including the negative excursions
# of the measurement noise — are clamped UP to it, so the log plot shows a clean
# baseline instead of gaps where the signal dips below zero. "Off" disables it.
FLOOR_OPTS = [(0.0, "Off"), (1e-14, "1e-14 A"), (1e-13, "1e-13 A"),
              (1e-12, "1e-12 A"), (1e-11, "1e-11 A")]

# C-SEM high voltage: operated ~900–1500 V; clamp generously and let the unit
# reject out-of-range. Exact ceiling + SHV value units are hardware-validated.
SEM_HV_MAX = 2200.0

SCAN_RANGES = [("1-50", "1–50 u"), ("1-100", "1–100 u"), ("1-200", "1–200 u"),
               ("12-50", "12–50 u")]
SPEED_OPTS = [(7, "0.1 s/u"), (8, "0.2 s/u"), (9, "0.5 s/u"),
              (10, "1 s/u"), (11, "2 s/u")]
# Resolution code (MST) → measurement points per amu. Confirmed on the real
# Prisma: MST=1 gives 32 points/amu (1568 pts over 1–50 u), matching the QMG
# step encoding (0→1/64 u, 1→1/32 u, 2→1/16 u, 3→1/8 u). Higher density = better
# resolution but a slower scan. The unit may clamp a requested code, so we read
# the effective value back rather than trust what we sent.
RES_OPTS = [(0, "Highest (64/u)"), (1, "High (32/u)"),
            (2, "Normal (16/u)"), (3, "Low (8/u)")]
PPA_FROM_MST = {0: 64, 1: 32, 2: 16, 3: 8}
# How the raw analog sweep is reduced to a spectrum. "peak" = one point per
# integer mass (the peak intensity in that ±0.5 u window) — the clean RGA bar
# view, robust to noise/dropped points. "analog" = the full raw sweep.
READOUT_OPTS = [("peak", "Peaks per mass"), ("analog", "Full analog scan")]

# Detector amplifier range. "auto" (AMO 1 + ARL) lets the electrometer choose
# its own sensitivity per point, free to descend to the most sensitive decade —
# but that per-point hunting/re-settling on the slow sensitive ranges can wedge
# a long-dwell (slow) sweep mid-scan. "fixed" (AMO 0 + ARA ,<decade>) pins one
# current decade for the whole sweep so the amp never hunts or re-settles. The
# fixed value is the full-scale-current decade exponent (−9 → 1e-9 A); more
# negative = more sensitive but slower to settle. AMO/ARA are read back to
# confirm what the unit actually applied (the ARA encoding is interop-derived).
RANGE_MODE_OPTS = [("auto", "Auto-range"), ("fixed", "Fixed range")]
FIXED_RANGE_OPTS = [(-7, "1e-7 A"), (-8, "1e-8 A"), (-9, "1e-9 A"),
                    (-10, "1e-10 A"), (-11, "1e-11 A")]
AUTO_RANGE_LOWER = -11      # ARL: most sensitive decade auto-range may use


class ProtocolError(Exception):
    pass


class DataLost(ProtocolError):
    """The data line an ENQ fetched arrived truncated (cut by the read timeout). The
    instrument has already handed that line over, so asking again does not repeat it: for
    MDB it returns the NEXT buffered point. The sweep drain counts it as a lost point."""


@dataclass(eq=False)
class _ControlCmd:
    """One queued control write. ``state``: 'queued' (in ``_write_q``), 'sending' (the
    poll thread has it on the wire), then 'done' (ACKed), 'failed' (``error`` says
    why; for a command never sent it ends in '— control not sent') or 'cancelled'
    (withdrawn unsent by a timed-out writer). ``done`` is set on 'done' / 'failed' /
    'cancelled'. Transitions out of 'queued' happen under the device's ``_q_lock``.
    Compared by identity (eq=False)."""

    sink_id: str
    value: object
    state: str = "queued"
    error: str | None = None
    done: threading.Event = field(default_factory=threading.Event)


def _parse_sdt(r: str) -> str:
    return "SEM" if (r.strip() and int(r) > 0) else "Faraday"


# sink id -> (the query that reads its state back, the parser of the reply). Read at
# connect and after a reopen (_read_control_state), and after each ACKed control.
_CONTROL_READBACK = {
    "filament": ("FIE", lambda r: r.strip() == "1"),
    # SEM reads back as 'on,actualHV' e.g. '1,1248' — the on/off is field 0.
    "multiplier": ("SEM", lambda r: r.split(",")[0].strip() == "1"),
    "detector": ("SDT", _parse_sdt),
    "sem_voltage": ("SHV", lambda r: float(r.split(",")[0].strip())),
}


# Opt-in raw-protocol trace for hardware bring-up: run with FERRODAC_QMS_DEBUG=1
# to dump every mnemonic + its raw reply to stderr (CRU/MBH/MDB scan draining).
_DEBUG = bool(os.environ.get("FERRODAC_QMS_DEBUG"))


def _dbg(msg: str) -> None:
    if _DEBUG:
        print(f"[qms200] {msg}", file=sys.stderr, flush=True)


# A measurement value is a single signed float in scientific notation, e.g.
# '+1.00300E-11'. Anything else on the MDB channel is a stray/partial frame.
_VALUE_RE = re.compile(r"^[+-]?\d+\.\d+E[+-]?\d+$")


# --------------------------------------------------------------------------- #
#  Serial link (ACK/ENQ, hardened)
# --------------------------------------------------------------------------- #
class _Link:
    def __init__(self, ser, port: str, baud: int):
        self.ser = ser
        self.port = port
        self.baud = baud

    def _send(self, mnemonic: str, flush: bool = True) -> None:
        # `flush` clears stale RX before a command. It is left ON for config /
        # control / MBH, but turned OFF for the rapid per-point MDB drain: at
        # speed the reset chops bytes out of an in-flight value and desyncs the
        # framing (seen as half-values like b'8258E-12').
        if flush:
            try:
                self.ser.reset_input_buffer()
            except Exception:
                pass
        self.ser.write(mnemonic.encode("ascii") + CR)
        self.ser.flush()
        try:
            resp = read_line(self.ser, LF)
        except TruncatedLine as exc:       # cut by the read timeout: no complete ACK/NAK
            raise ProtocolError(f"truncated reply to {mnemonic!r}: {exc.fragment!r}") from exc
        resp = resp.lstrip(b"\r\n\x00")
        if not resp:
            raise ProtocolError(f"no ACK to {mnemonic!r}")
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
        except TruncatedLine as exc:       # '+1.00300E-1' of '+1.00300E-11' is no value
            raise DataLost(f"truncated data line {exc.fragment!r}") from exc
        if not line:
            raise ProtocolError("no data after ENQ")
        return line.decode("ascii", "replace").strip("\r\n \t")

    def query(self, mnemonic: str, attempts: int = 3, flush: bool = True) -> str:
        """Send ``mnemonic`` and fetch its data line, retrying a failed exchange (resync +
        a short back-off) up to ``attempts`` times. With ``attempts=1`` the original error
        is re-raised as is (a ``DataLost`` stays distinguishable) and the caller owns the
        recovery; otherwise the last error is wrapped in ``ProtocolError``."""
        last = None
        for _ in range(attempts):
            try:
                self._send(mnemonic, flush=flush)
                resp = self._enquire()
                _dbg(f"{mnemonic!r} -> {resp!r}")
                return resp
            except ProtocolError as exc:
                last = exc
                _dbg(f"{mnemonic!r} !! {exc}")
                if attempts == 1:
                    raise
                self.resync()
                time.sleep(0.05)
        raise ProtocolError(f"{mnemonic} failed: {last}")

    def resync(self) -> None:
        """Drop any unread/partial frame so the next query re-aligns."""
        try:
            self.ser.reset_input_buffer()
        except Exception:
            pass

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass


def _open_serial(port: str, baud: int, timeout: float = 0.8):
    return serial.Serial(
        port, baud, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE, timeout=timeout, write_timeout=timeout,
        **posix_exclusive_kwargs())


@dataclass
class ProbeResult:
    port: str
    baud: int
    analyzer: int
    serial: str = ""
    usb_interface: str = ""   # USB interface of the port ('' when unknown): tells
    #                           the ports of a multi-port adapter apart (_hardware_ident)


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


def list_ports() -> list:
    return [p.device for p in serial.tools.list_ports.comports()] if HAVE_SERIAL else []


def probe_port(port: str, baudrates=PROBE_BAUDRATES):
    """Identify a QMG analyzer on a port (CMO ,1 → SQA); open/identify/close. None when
    it is not one, or cannot be opened; an open that fails because the port is busy
    (``port_busy``) raises instead, so discovery caches no verdict."""
    for baud in baudrates:
        try:
            ser = _open_serial(port, baud)
        except Exception as exc:
            if port_busy(exc):
                raise                        # held by someone else: no verdict yet
            return None
        try:
            time.sleep(0.15)
            ser.reset_input_buffer()
            link = _Link(ser, port, baud)
            for _ in range(3):
                try:
                    link.query("CMO ,1")            # ASCII / computer control
                    sqa = link.query("SQA").strip()
                    if sqa in ("0", "1", "4"):       # a QMG-family analyzer
                        ser.close()
                        return ProbeResult(port, baud, int(sqa))
                except ProtocolError:
                    pass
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
class QMS200Device(BaseDevice):
    driver = "qms200"
    discoverable = True

    _cache: dict = {}
    _active_ports = PORTS_IN_USE     # SHARED across all serial drivers (arbiter)
    _cls_lock = SERIAL_LOCK

    def __init__(self, probe: ProbeResult):
        self._port = probe.port
        self._baud = probe.baud
        self._atype = probe.analyzer
        model = ANALYZER.get(probe.analyzer, "Pfeiffer QMG")
        options = [
            Option("range", "Scan range", tuple(SCAN_RANGES), "1-50"),
            Option("speed", "Scan speed", tuple(SPEED_OPTS), 7),
            Option("resolution", "Resolution", tuple(RES_OPTS), 2),
            Option("range_mode", "Detector range", tuple(RANGE_MODE_OPTS), "auto"),
            Option("fixed_range", "Fixed range", tuple(FIXED_RANGE_OPTS), -9),
            Option("readout", "Readout", tuple(READOUT_OPTS), "peak"),
            Option("mass_offset", "Mass offset", tuple(OFFSET_OPTS), 0.0),
            Option("floor", "Noise floor", tuple(FLOOR_OPTS), 1e-13),
        ]
        super().__init__(
            instance_id=f"qms:{probe.port}",
            name=model,
            interface=Interface(kind="rs232",
                                params={"port": probe.port, "baud": probe.baud}),
            sources=[Source(id="spectrum", name="Mass spectrum", unit="",
                            modality=Modality.WAVEFORM, dtype="trace",
                            prefer_log=True)],
            sinks=[
                Sink(id="filament", name="Filament", kind=SinkKind.TOGGLE,
                     value=False),
                Sink(id="detector", name="Detector", kind=SinkKind.ENUM,
                     params=(Param("mode", "str", options=("Faraday", "SEM")),),
                     value="Faraday"),
                Sink(id="multiplier", name="Multiplier (SEM HV)",
                     kind=SinkKind.TOGGLE, value=False),
                Sink(id="sem_voltage", name="SEM voltage", kind=SinkKind.SETPOINT,
                     params=(Param("v", "float", "V",
                                   minimum=0.0, maximum=SEM_HV_MAX),),
                     value=900.0),
                Sink(id="smoothing", name="Smoothing", kind=SinkKind.ENUM,
                     params=(Param("w", "str", options=tuple(SMOOTH_AMU)),),
                     value="Off"),
                Sink(id="average", name="Average sweeps", kind=SinkKind.ENUM,
                     params=(Param("n", "str",
                                   options=("1", "2", "4", "8", "16", "32")),),
                     value="1"),
                # Route a total-pressure gauge here (or set manually): each sweep
                # is scaled so its integral equals this pressure, turning the
                # arbitrary ion currents into real partial pressures. 0 = off.
                Sink(id="ref_pressure", name="Normalize to pressure",
                     kind=SinkKind.SETPOINT,
                     params=(Param("p", "float", "mbar", minimum=0.0),),
                     value=0.0),
            ],
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=1.0,
                             default_hz=0.5, min_hz=0.02, max_hz=2.0),
            primary_source="spectrum",
            hardware_id=f"QMS200:{_hardware_ident(probe)}",
            port_identity=not usb_serial_is_own(probe.serial),
            model=f"Pfeiffer {model}",
            options=options,
        )
        self._link = None
        self._port_claim = PortClaim(probe.port)   # held while connected (arbiter)
        # _io_lock is provided by BaseDevice (re-entrant, platform-serialized)
        self._last_reopen = 0.0
        # Control writes (_ControlCmd) and option changes are queued by the writer (the
        # device's lane) and applied by the poll thread at a safe serial boundary, so
        # no writer waits on the io lock a scan holds. deque append/len are atomic in
        # CPython, so the poll thread checks the queue lock-free mid-sweep; _q_lock
        # guards the commands' state transitions (pop / withdraw / fail). It is never
        # held across serial I/O and is not the io lock.
        self._write_q: deque = deque()
        self._q_lock = threading.Lock()
        self._reconfig_pending = False
        # The actual scan parameters READ BACK from the instrument (never the
        # values we *sent* — the unit may clamp them). A completed sweep of N
        # points is `linspace(actual_first, actual_last, N)`: the count is
        # authoritative, so masses can't drift. _expected_n (the full point
        # count) is learned from a completed sweep to place live partial frames;
        # the first sweep estimates it from the read-back resolution.
        self._actual_first = 1.0
        self._actual_last = 50.0
        self._actual_mst = 1
        self._expected_n = None
        # Rolling sweep-average (driver-level, noise drops as √N). _avg_n is set
        # from the "Average sweeps" sink; _avg_buf holds recent sweeps resampled
        # onto a fixed mass grid. Only the poll thread touches _avg_buf.
        self._avg_n = 1
        self._avg_buf: list = []
        self._smooth_amu = 0.0       # within-sweep boxcar window (amu); 0 = off
        # Total-pressure normalisation: scale each sweep so its integral equals
        # _ref_pressure (written via the ref_pressure sink, e.g. routed from a
        # gauge). _norm_scale carries the last scale onto live partial frames.
        self._ref_pressure = 0.0
        self._norm_scale = None
        # MDB points the most recent _drain_scan lost to truncated data lines (DataLost):
        # each one is a point missing from that sweep.
        self._last_sweep_lost = 0
        self._apply_scan_params()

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
            # never sure: one digit is no name. And a sure find is looked at again and
            # again, but this probe takes the analyzer over (CMO ,1: computer control)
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

    # -- scan configuration --------------------------------------------------
    def _apply_scan_params(self) -> None:
        rng = str(self._option_values.get("range", "1-50"))
        try:
            first, last = (int(x) for x in rng.split("-"))
        except ValueError:
            first, last = 1, 50
        self._first, self._last = first, last
        self._speed = int(self._option_values.get("speed", 9))
        self._mst = int(self._option_values.get("resolution", 1))
        self._readout = str(self._option_values.get("readout", "peak"))
        self._offset = float(self._option_values.get("mass_offset", 0.0))
        self._floor = float(self._option_values.get("floor", 1e-13))
        self._range_mode = str(self._option_values.get("range_mode", "auto"))
        self._fixed_range = int(self._option_values.get("fixed_range", -9))

    def _configure_scan(self) -> None:
        """Program the analyzer for a mass scan (idempotent)."""
        link = self._link
        width = max(1, self._last - self._first)
        cmds = [
            "CMO ,1",            # ASCII control
            "CYM ,0",            # single (not multi) channel mode
            "SMC ,0",            # channel 0
            "MMO ,0",            # mass-scan mode
            "MRE ,1",            # resolve peak
            f"MST ,{self._mst}",
            f"MSD ,{self._speed}",
            f"MFM ,{self._first}",
            f"MWI ,{width}",
        ]
        if self._range_mode == "fixed":
            # pin one current decade — the amp never hunts/re-settles mid-sweep
            cmds += ["AMO ,0", f"ARA ,{self._fixed_range}"]
        else:
            # auto-range, free down to the most sensitive decade
            cmds += ["AMO ,1", f"ARL ,{AUTO_RANGE_LOWER}"]
        for cmd in cmds:
            link.query(cmd)
        self._read_scan_params()

    def _read_scan_params(self) -> None:
        """Read the *effective* scan parameters back from the instrument and use
        them (not what we sent) to build the mass axis. The unit clamps codes —
        e.g. a requested MST 0 comes back as 1. `MFM` reads as a float ('1.00'),
        `MWI` as a signed int ('+49'). Falls back to the sent values on error."""
        link = self._link
        try:
            self._actual_first = float(link.query("MFM"))
            self._actual_last = self._actual_first + int(link.query("MWI"))
            self._actual_mst = int(link.query("MST"))
        except (ProtocolError, ValueError, IndexError) as exc:
            self._actual_first = float(self._first)
            self._actual_last = float(self._last)
            self._actual_mst = self._mst
            _dbg(f"param read-back failed ({exc}); using sent settings")
        # seed the expected full-sweep count from the read-back resolution; a
        # completed sweep then refines it.
        ppa = PPA_FROM_MST.get(self._actual_mst, 32)
        self._expected_n = int(round((self._actual_last - self._actual_first) * ppa)) + 1
        _dbg(f"read-back: first={self._actual_first} last={self._actual_last} "
             f"mst={self._actual_mst} → ~{self._expected_n} pts")
        # Confirm the detector range the unit actually applied — AMO (0 fixed /
        # 1 auto) and ARA (the active/fixed decade). Logged so a wrong-encoding
        # ARA shows up here rather than as a silently-clamped sensitivity.
        try:
            amo = self._link.query("AMO").strip()
            ara = self._link.query("ARA").strip()
            _dbg(f"detector range read-back: AMO={amo} ARA={ara} "
                 f"(requested {self._range_mode}"
                 f"{f'/{self._fixed_range}' if self._range_mode == 'fixed' else ''})")
        except (ProtocolError, ValueError, IndexError) as exc:
            _dbg(f"detector range read-back failed ({exc})")

    def _read_control_state(self) -> None:
        """Sync the filament / multiplier / detector / SEM-HV sinks to the instrument
        (_CONTROL_READBACK). Best effort: a sink whose read-back fails keeps its value."""
        for sink_id in _CONTROL_READBACK:
            self._readback_control(sink_id)

    def _readback_control(self, sink_id: str) -> None:
        """Read one control sink's state back from the instrument into _sink_values
        (best effort: on a failed query or an unparseable reply the value is kept)."""
        entry = _CONTROL_READBACK.get(sink_id)
        if entry is None or self._link is None:
            return
        cmd, parse = entry
        try:
            self._sink_values[sink_id] = parse(self._link.query(cmd))
        except (ProtocolError, ValueError):
            pass

    # -- control sinks (filament / detector / SEM) ---------------------------
    def write(self, sink_id: str, value=None) -> None:
        """Queue a control write and return at once, without the io lock (overrides
        BaseDevice.write, which wraps `_write` in the io guard). The poll thread holds
        that lock for a WHOLE multi-second sweep; waiting on it would delay even the
        enqueue by that sweep — the 'toggle takes forever' latency. Queued lock-free,
        the command is SEEN by the poll thread mid-sweep (a deque length check is
        atomic in CPython), which cuts the sweep short (see _drain_scan) and sends it
        on the very next cycle. The sink's shown value changes only once the
        instrument has ACKed the command (_service_writes); nothing reports the
        outcome to this caller — the DeviceManager writes through write_confirmed,
        which waits for it. Software sinks (average / smoothing / ref_pressure) are
        applied and shown inline. The value is coerced first (BaseDevice._coerce):
        a rejected value raises and is neither queued nor stored."""
        self._submit(sink_id, value, require_streaming=False)

    def write_confirmed(self, sink_id: str, value=None) -> None:
        """The DeviceManager's write (on the device's lane): queue the control like
        write() and wait for the instrument's ACK, so the lane op completes, and a
        failure is reported, on the instrument's answer. Software sinks apply inline.

        Raises RuntimeError at once when acquisition is not running (nothing would
        send it; nothing is queued). Waits up to _ACK_TIMEOUT for the poll thread to
        send it: if it is still unsent then, it is withdrawn (never sent) and
        TimeoutError('… not sent … — not applied') is raised; if it is on the wire, up
        to _INFLIGHT_TIMEOUT more for the ACK, then TimeoutError('… no acknowledgement
        … — state unknown'). A NAK / dropped link / disconnect / stop raises
        RuntimeError with the reason. Never retried: after a link drop the reopen
        reads the real state back, and the operator re-issues the command."""
        cmd = self._submit(sink_id, value, require_streaming=True)
        if cmd is not None:
            self._await_ack(cmd)

    def _submit(self, sink_id: str, value, *, require_streaming: bool):
        """Coerce and apply a software sink inline (None), or queue a serial control
        (its _ControlCmd). ``require_streaming``: refuse (RuntimeError) a serial
        control while acquisition is not running."""
        schema = self._sink_schema(sink_id)
        if schema is None:
            raise KeyError(f"no sink {sink_id!r} on {self._instance_id}")
        if schema.kind != SinkKind.ACTION:
            value = self._coerce(schema, value)
        if sink_id in _SOFTWARE_SINKS:
            self._write(schema, value)       # software: no serial, no lock
            self._sink_values[sink_id] = value
            return None
        cmd = _ControlCmd(sink_id, value)
        with self._q_lock:                   # atomic with _fail_pending (stop/disconnect)
            if require_streaming and not self._streaming:
                raise RuntimeError("QMS 200 is not acquiring — control not sent")
            self._write_q.append(cmd)
        return cmd

    def _await_ack(self, cmd: _ControlCmd) -> None:
        """Wait for ``cmd`` (see write_confirmed); return when it was ACKed."""
        if not cmd.done.wait(_ACK_TIMEOUT):
            with self._q_lock:
                if cmd.state == "queued":         # never reached the wire: withdraw it
                    cmd.state = "cancelled"
                    cmd.error = (f"{cmd.sink_id}: not sent within {_ACK_TIMEOUT:g} s "
                                 "(QMS 200 busy or link down) — not applied")
                    try:
                        self._write_q.remove(cmd)
                    except ValueError:
                        pass
                    cmd.done.set()
                    raise TimeoutError(cmd.error)
            if not cmd.done.wait(_INFLIGHT_TIMEOUT):
                raise TimeoutError(f"{cmd.sink_id}: no acknowledgement from the QMS 200 "
                                   f"within {_INFLIGHT_TIMEOUT:g} s — state unknown")
        if cmd.state != "done":
            raise RuntimeError(cmd.error or f"{cmd.sink_id}: control failed")

    def _write(self, sink, value) -> None:
        """Apply a SOFTWARE sink (average / smoothing / ref_pressure): no serial. The
        serial controls never come here — write() queues them for the poll thread
        (_service_writes), so they fire only when the user writes the sink; the ion
        source is never auto-enabled."""
        if sink.id == "average":                 # software-only, no serial
            try:
                self._avg_n = max(1, int(value))
            except (TypeError, ValueError):
                self._avg_n = 1
            return
        if sink.id == "smoothing":               # software-only, no serial
            self._smooth_amu = SMOOTH_AMU.get(value, 0.0)
            return
        if sink.id == "ref_pressure":            # software-only; routable from a gauge
            try:
                self._ref_pressure = max(0.0, float(value))
            except (TypeError, ValueError):
                self._ref_pressure = 0.0
            return

    def _on_option(self, key: str, value) -> None:
        # Update local scan params immediately (cheap), and flag the poll thread
        # to reprogram the analyzer between scans — no GUI-thread serial I/O.
        self._apply_scan_params()
        if key in ("resolution", "speed"):       # density may change → re-estimate
            self._expected_n = None              # from the read-back on reprogram
        if key in ("range", "resolution", "speed", "mass_offset"):
            self._avg_buf = []                   # grid moved → drop the average
            #                                      (floor/readout don't move it)
        if key in ("range", "resolution", "speed", "range_mode", "fixed_range"):
            self._reconfig_pending = True        # → reprogram + read params back
        #   range_mode/fixed_range only resend AMO/ARA — they don't move the mass
        #   grid, so the average buffer above is intentionally left intact.
        # "readout" / "mass_offset" are software-only: applied on the next frame,
        # no reprogram (the read-back axis stays valid).

    def _send_control(self, sink_id: str, value) -> None:
        """The actual serial send for a control sink (poll thread, IO lock held)."""
        if sink_id == "filament":
            self._link.query("FIE ,1" if value else "FIE ,0")
        elif sink_id == "multiplier":
            self._link.query("SEM ,1" if value else "SEM ,0")
        elif sink_id == "detector":
            self._link.query("SDT ,1" if value == "SEM" else "SDT ,0")
        elif sink_id == "sem_voltage":
            # Stage the multiplier HV; only physically applied while the
            # multiplier (SEM) is on, which the user controls separately.
            self._link.query(f"SHV ,{int(round(value))}")

    def _service_writes(self) -> None:
        """Send the queued controls, in order, onto the link. Poll thread, IO lock held.

        A command no longer 'queued' (withdrawn by its timed-out writer) is skipped.
        On the ACK the sink takes the value, then its read-back (best effort; the
        instrument's answer wins), the sink is marked dirty (the app re-announces) and
        the writer is released. The ACK makes the command done: a port error raised
        by the read-back (OSError / SerialException) still marks the sink dirty and
        the command done and releases the writer, then propagates to the poll loop.
        A refused command (NAK / no reply) fails with that error, its sink keeps the
        real state, and the link is dropped: the rest stay queued for the reopened
        link (whose reopen reads the state back); the failed one is not retried."""
        while self._link is not None:
            with self._q_lock:
                if not self._write_q:
                    return
                cmd = self._write_q.popleft()
                if cmd.state != "queued":
                    continue
                cmd.state = "sending"
            try:
                self._send_control(cmd.sink_id, cmd.value)
            except Exception as exc:
                cmd.error = str(exc) or type(exc).__name__
                cmd.state = "failed"
                cmd.done.set()
                if not isinstance(exc, ProtocolError):
                    raise
                self._drop_link(str(exc))
                break
            self._sink_values[cmd.sink_id] = cmd.value     # ACKed
            try:
                self._readback_control(cmd.sink_id)
            finally:                                      # ACKed: done even if the
                self._mark_sink_dirty()                   # read-back dies on the port
                cmd.state = "done"
                cmd.done.set()

    def _fail_pending(self, why: str) -> None:
        """Fail every control still queued ('<why> — control not sent'), releasing its
        writer; none of them is sent. A command already on the wire is left to the
        poll thread."""
        with self._q_lock:
            pending = list(self._write_q)
            self._write_q.clear()
            for cmd in pending:
                if cmd.state == "queued":
                    cmd.state = "failed"
                    cmd.error = f"{why} — control not sent"
                    cmd.done.set()

    def _poll_wake(self) -> bool:
        """A control or a reprogram is pending and the link is up: the poll loop
        ends its sleep so it goes out now, not one poll interval (up to 50 s) later.
        Without a link the next cycle could not send it (and would spin)."""
        return self._link is not None and (bool(self._write_q) or self._reconfig_pending)

    # -- lifecycle -----------------------------------------------------------
    def _connect(self) -> None:
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial not available")
        if self._link is not None:              # already connected (check()): a second open of
            self._link.close()                  # the port is refused, on Linux too
            self._link = None
        # claim before opening (waits for a discovery probe in flight); kept while
        # connected, released if the connect fails
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        try:
            self._open_link()
            try:
                self._firmware = self._link.query("SQA")  # analyzer-type echo
            except ProtocolError:
                self._firmware = None
            self._configure_scan()
            self._read_control_state()
        except BaseException:
            link, self._link = self._link, None   # a failed connect keeps no open handle
            try:
                if link is not None:
                    link.close()
            finally:
                self._port_claim.release()
            raise
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)

    def stop(self) -> None:
        """End acquisition (BaseDevice.stop), then fail the controls still queued:
        no poll thread is left to send them."""
        super().stop()
        self._fail_pending("acquisition stopped")

    def _disconnect(self) -> None:
        self._fail_pending("QMS 200 disconnected")
        with self._io_lock:
            if self._link is not None:
                try:
                    self._link.query("FIE ,0")   # leave the filament off
                except Exception:
                    pass
                self._link.close()
                self._link = None
        self._port_claim.release()

    def _open_link(self) -> None:
        self._link = _Link(_open_serial(self._port, self._baud), self._port, self._baud)

    def _reopen(self) -> bool:
        now = time.monotonic()
        if now - self._last_reopen < 3.0:
            return False
        self._last_reopen = now
        try:
            self._open_link()
            self._configure_scan()
            # the controls may have changed while the link was down (a failed command
            # is not retried): show the instrument's real state again
            self._read_control_state()
            self._mark_sink_dirty()
            return True
        except Exception as exc:
            self._last_error = str(exc)
            return False

    def _drop_link(self, msg: str) -> None:
        self._last_error = msg
        if self._link is not None:
            self._link.close()
            self._link = None

    # -- data plane ----------------------------------------------------------
    def _empty(self):
        lo, hi = self._actual_first, self._actual_last
        n = max(2, int(round(hi - lo)) + 1)
        x = np.linspace(lo, hi, n)
        return Trace(x, np.full(n, np.nan), x_label="m/z", y_label="Intensity",
                     x_lo=float(lo), x_hi=float(hi))

    def _ppa(self, n_full: int) -> float:
        """Points per amu implied by a full sweep of `n_full` points."""
        span = self._actual_last - self._actual_first
        return (n_full - 1) / span if span > 0 and n_full > 1 else _DEFAULT_PPA

    def _axis(self, n: int, complete: bool) -> np.ndarray:
        """The m/z of `n` sequential points, from the READ-BACK first/last mass.
        A complete sweep spans [first, last] exactly (linspace over its real
        count — the count is authoritative, so masses can't drift). A partial
        fills from the left at the full-sweep spacing so points land correctly
        before the sweep finishes."""
        first = self._actual_first + self._offset
        last = self._actual_last + self._offset
        if complete:
            return np.linspace(first, last, max(2, n))
        n_full = max(self._expected_n or n, 2)
        step = (last - first) / (n_full - 1) if n_full > 1 else 1.0
        return first + np.arange(n) * step

    def _reduce(self, x, y, sigma=None) -> Trace:
        """Apply the readout reduction to a (mass, intensity) signal, carrying an
        optional per-point noise array. In "peak" each integer mass becomes the
        peak intensity in its ±0.5 u window (and that point's noise), which
        collapses the dense, log-unfriendly analog sweep into a clean per-mass
        spectrum and rejects single-point noise/valley spikes."""
        if self._readout == "peak":
            masses = np.arange(self._first, self._last + 1, dtype=float)
            inten = np.full(len(masses), np.nan)
            sig = np.full(len(masses), np.nan) if sigma is not None else None
            for k, m in enumerate(masses):
                sel = (x >= m - 0.5) & (x <= m + 0.5)
                vals = y[sel]
                ok = np.isfinite(vals)
                if ok.any():
                    j = np.flatnonzero(sel)[ok][np.argmax(vals[ok])]
                    inten[k] = y[j]
                    if sigma is not None:
                        sig[k] = sigma[j]
            x, y, sigma = masses, inten, sig
        if self._floor > 0:                      # clamp sub-floor / negative noise
            y = np.where(y < self._floor, self._floor, y)   # NaN (no data) preserved
        return Trace(x, y, x_label="m/z", y_label="Intensity", y_unit="A",
                     x_lo=float(self._first), x_hi=float(self._last), sigma=sigma)

    def _smooth(self, y: np.ndarray, ppa: float) -> np.ndarray:
        """Within-sweep boxcar: average the dense raw points over a window of
        `smooth_amu` (converted to points via the sweep density `ppa`). Reduces
        per-point noise; kept under 1 u so the peaks aren't blurred.

        Edge-normalised: where the window runs past either end of the sweep it
        averages only the points it covers (rather than zero padding), so the
        first/last masses are not attenuated. `y` never holds NaN here
        (_drain_scan keeps only _VALUE_RE matches), so no NaN handling."""
        w = int(round(self._smooth_amu * ppa))
        if w < 2 or w >= len(y):
            return y
        k = np.ones(w) / w
        num = np.convolve(y, k, mode="same")
        den = np.convolve(np.ones_like(y), k, mode="same")
        return num / den

    def _normalize(self, trace: Trace, recompute: bool) -> Trace:
        """Scale the spectrum so its integral equals the reference pressure, so
        peaks read as real partial pressures. The scale is recomputed from a
        completed sweep's full integral and reused (`_norm_scale`) on partial
        frames, which span only part of the spectrum. 0 reference = off."""
        if self._ref_pressure <= 0:
            return trace
        if recompute:
            total = float(np.nansum(np.clip(trace.y, 0.0, None)))
            if total > 0:
                self._norm_scale = self._ref_pressure / total
        if self._norm_scale:
            trace.y = trace.y * self._norm_scale
            if trace.sigma is not None:
                trace.sigma = trace.sigma * self._norm_scale
            trace.y_unit = "mbar"
        return trace

    def _make_trace(self, points) -> Trace:
        """Reduce one raw sweep (smoothed, no averaging) — for live partials."""
        n = len(points)
        y = self._smooth(np.asarray(points, dtype=float),
                         self._ppa(self._expected_n or n))
        trace = self._reduce(self._axis(n, complete=False), y)
        return self._normalize(trace, recompute=False)

    def _make_avg_trace(self, points) -> Trace:
        """Reduce a completed sweep: within-sweep smoothing, then rolling-average
        the last N sweeps (noise ∝ 1/√N). Sweeps are resampled onto a fixed mass
        grid so small per-sweep length differences don't matter."""
        n = len(points)
        y = self._smooth(np.asarray(points, dtype=float), self._ppa(n))
        if self._avg_n <= 1:
            self._avg_buf = []
            trace = self._reduce(self._axis(n, complete=True), y)
        else:
            x = self._axis(n, complete=True)
            lo, hi = self._actual_first + self._offset, self._actual_last + self._offset
            grid = np.linspace(lo, hi, max(2, int(round((hi - lo) * _GRID_PPA)) + 1))
            gy = np.interp(grid, x, y, left=np.nan, right=np.nan)
            buf = self._avg_buf
            if buf and len(buf[0]) != len(gy):   # grid changed → restart
                buf = []
            buf.append(gy)
            del buf[:-self._avg_n]                # keep only the last N
            self._avg_buf = buf
            stack = np.vstack(buf)
            with warnings.catch_warnings():       # edge grid points can be all-NaN
                warnings.simplefilter("ignore", RuntimeWarning)
                avg = np.nanmean(stack, axis=0)
                # measured per-mass noise of the average = sweep std / sqrt(N)
                sd = (np.nanstd(stack, axis=0) / np.sqrt(len(buf))
                      if len(buf) >= 2 else None)
            trace = self._reduce(grid, avg, sigma=sd)
        return self._normalize(trace, recompute=True)

    def _read(self, source):
        with self._io_lock:
            if self._link is None and not self._reopen():
                return self._empty(), 1
            if self._reconfig_pending:              # apply option changes here,
                self._reconfig_pending = False      # between scans (coherent axis)
                try:
                    self._configure_scan()
                except ProtocolError as exc:
                    self._drop_link(str(exc))
                    return self._empty(), 1
            self._service_writes()                  # apply queued controls (between sweeps)
            t0 = time.monotonic()
            try:
                self._link.query("CRU ,2")          # start a sweep
                points, complete = self._drain_scan(source)
            except ProtocolError as exc:
                self._drop_link(str(exc))
                return self._empty(), 1
        if self._reconfig_pending:                  # a setting changed mid-sweep →
            return self._empty(), 1                 # discard this mixed/partial scan
        if not complete or len(points) < 2:
            self._last_error = (f"sweep ended incomplete ({len(points)} point(s)) "
                                "— FERRODAC_QMS_DEBUG=1 for the MBH/MDB trace")
            _dbg(f"sweep incomplete: {len(points)} pts in {time.monotonic()-t0:.1f}s")
            return self._empty(), 1
        # Authoritative full count → density for the next sweep's live partials.
        self._expected_n = len(points)
        _dbg(f"sweep complete: {len(points)} pts in {time.monotonic()-t0:.1f}s "
             f"({self._actual_first:.0f}-{self._actual_last:.0f} u, "
             f"{self._ppa(len(points)):.0f}/amu, avg {self._avg_n})")
        return self._make_avg_trace(points), 0

    def _drain_scan(self, source=None):
        """Read one sweep **deterministically**: pull points (MDB) as the buffer
        header (MBH) reports them available, and conclude the sweep is complete
        only when MBH **field [0] flips to 1** (the instrument's measurement-done
        flag) and the buffer has drained. Crucially, an empty buffer alone is
        NOT the end — mid-sweep it momentarily empties, which the old timing
        heuristic mistook for completion and truncated the sweep. Returns
        ``(points, complete)`` and emits throttled partial frames while draining.
        Each MDB is asked exactly once: a truncated data line (``DataLost``) is a point
        lost, counted in ``_last_sweep_lost`` — re-asking would return the next point.
        """
        points: list = []
        dropped = emitted = resyncs = 0
        self._last_sweep_lost = 0
        last_partial = drain_start = last_progress = time.monotonic()
        # Backstop only — normal completion is the field-[0] flag, not a timer.
        # Sized to the expected point count (per-point serial readout dominates).
        deadline = drain_start + max(60.0, (self._expected_n or 400) * 0.08 + 30.0)

        def maybe_emit():
            nonlocal last_partial, emitted
            now = time.monotonic()
            if (source is not None and self._emit is not None
                    and points and now - last_partial >= 0.04):
                self._emit(Reading(self.data_id, source.id, time.time(),
                                   self._make_trace(points), 0, partial=True))
                last_partial = now
                emitted += 1

        while self._streaming and time.monotonic() < deadline:
            if self._reconfig_pending or self._write_q:   # option OR control change →
                break                                     # end the sweep early; the
            #   partial is discarded and _read services the write at the top of the
            #   NEXT cycle (a safe between-sweeps boundary — same path reconfig uses),
            #   which starts at once (_poll_wake ends the poll sleep), so a
            #   filament/SEM toggle lands in ~one MBH round-trip, not a full sweep.
            #   The MDB loop below stops mid-batch for the same reasons.
            n0 = len(points)
            try:
                hdr = self._link.query("MBH").split(",")
                running = int(hdr[0])               # 1 = measurement complete
                avail = int(hdr[3]) if len(hdr) > 3 else 0
            except (ProtocolError, ValueError, IndexError):
                running, avail = 0, 0
            for _ in range(avail):
                if not self._streaming or self._write_q or self._reconfig_pending:
                    break                           # stopped / control / option change
                try:
                    raw = self._link.query("MDB", flush=False, attempts=1)
                except DataLost as exc:
                    # The point arrived cut and the instrument has moved past it
                    # (read_line already dropped its tail): count it, keep draining.
                    self._last_sweep_lost += 1
                    _dbg(f"MDB point lost: {exc}")
                    continue
                except ProtocolError as exc:
                    self._link.resync()             # genuine desync → re-poll MBH
                    resyncs += 1
                    _dbg(f"MDB resync #{resyncs}: {exc}")
                    break
                if _VALUE_RE.match(raw):
                    points.append(float(raw))
                else:
                    # A stray non-value frame jumped the queue (e.g. '3,4,10').
                    # Skip it without flushing so the real values stay aligned.
                    dropped += 1
                    _dbg(f"skipped stray MDB frame {raw!r}")
                maybe_emit()
            now = time.monotonic()
            if len(points) > n0:                    # made progress this poll
                last_progress = now
            if running == 1 and avail == 0:         # ← deterministic completion
                _dbg(f"complete: {len(points)} pts, {emitted} partial(s), "
                     f"{dropped} stray(s), {self._last_sweep_lost} lost")
                return points, True
            if avail == 0:
                # Still measuring (running != 1) but no data. A brief gap is
                # normal; a long one means the sweep stalled (device buffer wedged
                # or a desync) — abort so the poll loop starts a fresh sweep
                # promptly instead of waiting out the full backstop deadline.
                if points and now - last_progress > _STALL_TIMEOUT:
                    _dbg(f"sweep STALLED at {len(points)} pts (no data for "
                         f"{now - last_progress:.0f}s) — restarting")
                    return points, False
                time.sleep(_POLL_IDLE)              # back off — don't flood MBH
            if resyncs > 30:                        # runaway desync — bail
                _dbg("too many resyncs, aborting drain")
                break
            maybe_emit()
        return points, False                        # aborted / timed out
