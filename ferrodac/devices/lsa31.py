"""Ferrovac LSA3.1 ion-pump HV controller — portable UHV pump monitor/control.

Two layers, following the keithley6221 pattern, so the instrument logic is
reusable outside ferroDAC (cal stations, flashing scripts):

  * :class:`LSA31` — a controller needing only pyserial plus the Qt-free
    ``ferrodac.core.serial_connect`` helpers, speaking the LSA3.1's line-oriented
    SCPI-style ASCII protocol (see the firmware repo's ``docs/programming-manual.md``).
    Plain synchronous methods; no Qt.
  * :class:`LSA31Device` — the thin ferroDAC ``BaseDevice`` wrapper: five scalar
    sources sharing one acquisition instant, an HV-output toggle sink, and pump
    sensitivity / averaging-filter options.

Link: USB CDC virtual COM port (or the rear UART), **115200 8N1, no flow
control, LF terminator**. Every command answers exactly one line within ~0.8 s.
A command line holds at most ``MAX_LINE`` (23) characters before the LF: the
rear UART's line buffer (firmware v0.12.0) is the binding one.

    *IDN?          -> "Ferrovac,LSA3.1,<serial>,<fw>"
    MEAS?          -> "<I_A>,<P_mbar>,<HV_V>,<T_C>,<Vbat_V>,<0xSS>"   (one instant)
    OUTP ON|OFF    -> "OK" | 'ERR,4,"..."' (refused, e.g. battery critical)
    CONF:PUMP:SENS <S> / CONF:FILT <n>     pump sensitivity / averaging window (RAM)
    CAL?           -> "ch=curr;offset=<n>;sens=<A/count>;...;date=<d>;..."  (the record)
    CAL:STOR       -> "OK"  commit the WHOLE RAM record (calibration + settings) to EEPROM

SAFETY (from the manual, §3.1): NEVER open the USB port at 1200 baud — on this
hardware a 1200-baud open is the bootloader-activation signal and resets the
instrument into firmware-update mode. This driver only ever opens at 115200.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional, TypeVar

from ..core.base import BaseDevice
from ..core.serial_arbiter import (PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports,
                                   probe_claimed)
from ..core.serial_connect import (
    TruncatedLine,
    open_and_identify,
    port_busy,
    posix_exclusive_kwargs,
    read_line,
)
from ..core.device import (
    Interface,
    Modality,
    Option,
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

BAUD = 115200        # NEVER 1200 — that is the bootloader trigger (manual §3.1)
TERM = b"\n"

# The longest command line the instrument takes on EVERY port, in characters before
# the LF. Firmware v0.12.0 (src/main.cpp) assembles a line in a 24-byte buffer on the
# rear UART (112 on USB) and keeps one byte for the NUL, so 23. A longer line is not
# refused: the firmware drops what it holds and keeps reading, so the line's TAIL is
# parsed as a command of its own (ERR,1 "unknown command"), or nothing answers at all.
# _exchange refuses such a line before anything is written.
MAX_LINE = 23

# Significant digits a pump sensitivity is sent with: the value field of
# "CONF:PUMP:SENS <v>" holds MAX_LINE - 15 = 8 characters.
SENS_DIGITS = 4
_SENS_CMD = "CONF:PUMP:SENS "

# *TST? failure bits (manual §6.1)
TST_ID_CORRUPT = 0x01    # identity block in EEPROM present but corrupt
TST_CAL_CORRUPT = 0x02   # calibration block in EEPROM present but corrupt

# MEAS? status byte (manual §5.3)
ST_OVERLOAD = 0x01   # current above positive full scale — reading invalid
ST_UNDERRANGE = 0x02  # current below negative full scale — reading invalid
ST_NO_TSENS = 0x04   # no temperature sensor fitted
ST_HV_ON = 0x08      # state flag, not a fault
ST_BATT_LOW = 0x10   # warning — data still valid
ST_BATT_CRIT = 0x20  # shut-off imminent — data still valid
ST_SETTLING = 0x40   # readings stabilising after power-on


class LSA31Error(Exception):
    pass


class LSA31NotStored(LSA31Error):
    """A setting the instrument has APPLIED (it is live in RAM) but that was not
    stored to its EEPROM, so it is lost at the next power-off."""


def _sens_arg(mbar_per_a: float) -> str:
    """The value field of ``CONF:PUMP:SENS``: ``mbar_per_a`` rounded to SENS_DIGITS
    significant digits, in the shorter of its plain and exponent forms (0.01763,
    27000, 1.2e-5, 1e6; the firmware's strtod reads them all). Raises LSA31Error
    for a value that is not finite and > 0 (the firmware takes any number: 0 means
    "no pump", and a negative or absurd one would be applied as is), or one whose
    form does not fit the command line."""
    v = float(mbar_per_a)
    if not math.isfinite(v) or v <= 0:
        raise LSA31Error(f"pump sensitivity must be a finite number > 0 mbar/A, not {v:g}")
    sci = f"{v:.{SENS_DIGITS - 1}e}"                     # '1.763e-02'
    mant, _, exp = sci.partition("e")
    if "." in mant:
        mant = mant.rstrip("0").rstrip(".")
    short_sci = f"{mant}e{int(exp)}"                      # '1.763e-2'
    plain = format(Decimal(sci).normalize(), "f")         # '0.01763'
    text = min((plain, short_sci), key=len)               # a tie keeps the plain form
    room = MAX_LINE - len(_SENS_CMD)
    if len(text) > room:
        raise LSA31Error(
            f"pump sensitivity {v:g} mbar/A cannot be sent: {text!r} is {len(text)} "
            f"characters and an LSA3.1 command line leaves {room} for the value")
    return text


def parse_cal_record(raw: str) -> dict[str, str]:
    """CAL?'s ``key=value;...`` record as a dict (firmware protocol.cpp: ch, offset,
    sens, n, rmse, r2, sens_se, offset_se, lo, hi, hv_gain, pump_sens, date, ref,
    pump_ref, filt, ver). The first occurrence of a key wins: ``ref`` and
    ``pump_ref`` are free text and may themselves hold ``;`` or ``=``."""
    rec: dict[str, str] = {}
    for field in raw.split(";"):
        key, sep, value = field.partition("=")
        key = key.strip()
        if sep and key and key not in rec:
            rec[key] = value.strip()
    return rec


def cal_record_is_default(rec: dict[str, str]) -> bool:
    """True when a CAL? record holds the factory defaults rather than a calibration:
    the identity current calibration (``sens`` 1, ``offset`` 0) that calDefaults
    loads when the stored record is blank or corrupt (or after CAL:DEF), or no
    calibration date (every commissioned unit has one). Raises LSA31Error when the
    record lacks a parseable ``sens``/``offset``."""
    try:
        sens = float(rec["sens"])
        offset = float(rec["offset"])
    except (KeyError, ValueError) as exc:
        raise LSA31Error(f"unparseable CAL? record {rec!r}") from exc
    return (sens == 1.0 and offset == 0.0) or not rec.get("date")


# --------------------------------------------------------------------------- #
#  Reusable, dependency-free controller
# --------------------------------------------------------------------------- #
class LSA31:
    """Synchronous control of an LSA3.1 over its serial/USB-CDC line.

    pyserial plus the Qt-free ``serial_connect`` helpers — safe to import from
    non-ferroDAC code::

        with LSA31("/dev/ttyACM0") as lsa:
            print(lsa.idn())
            m = lsa.meas()
            if m.status & ST_BATT_CRIT:
                ...
    """

    def __init__(self, port: str, baud: int = BAUD, timeout: float = 1.0):
        if baud == 1200:                       # defence in depth (manual §3.1)
            raise LSA31Error("1200 baud is the LSA3.1 bootloader trigger")
        self.port = port
        self.baud = baud
        self.timeout = timeout                 # manual §4.3: answers within ~0.8 s
        self._ser = None

    # -- link ----------------------------------------------------------------- #
    def open(self) -> "LSA31":
        if not HAVE_SERIAL:
            raise LSA31Error("pyserial not available")
        self._ser = serial.Serial(
            self.port, self.baud, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE, timeout=self.timeout, write_timeout=self.timeout,
            **posix_exclusive_kwargs())        # exclusive on POSIX (issue #6) — was missing here
        time.sleep(0.15)                       # let the CDC device settle after open
        try:
            self._ser.reset_input_buffer()
        except Exception:
            pass
        return self

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "LSA31":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    def _exchange(self, line: str) -> str:
        """One command line -> one LF-terminated response line (manual §4.1/§4.2); a
        response cut by the read timeout raises instead of being parsed."""
        if self._ser is None:
            raise LSA31Error("port not open")
        if len(line) > MAX_LINE:              # never sent: its tail would run as a command
            raise LSA31Error(f"command {line!r} is {len(line)} characters; an LSA3.1 "
                             f"command line holds at most {MAX_LINE}")
        try:
            self._ser.reset_input_buffer()
            self._ser.write(line.encode("ascii") + TERM)
            self._ser.flush()
            resp = read_line(self._ser, TERM)
        except TruncatedLine as exc:
            raise LSA31Error(f"truncated response to {line!r}: {exc.fragment!r}") from exc
        except Exception as exc:  # pragma: no cover - hardware I/O
            raise LSA31Error(f"exchange {line!r} failed: {exc}") from exc
        text = resp.decode("ascii", "replace").strip("\r\n \t")
        if not text:
            raise LSA31Error(f"no response to {line!r}")
        return text

    def query(self, line: str) -> str:
        """A `...?` query: returns the data line (which is never `ERR,...`
        for a well-formed query, but check anyway so a refused/unknown query
        fails loudly instead of being parsed as data)."""
        resp = self._exchange(line)
        if resp.startswith("ERR,"):
            code, msg = self._parse_err(resp)
            raise LSA31Error(f"instrument error {code}: {msg}")
        return resp

    def command(self, line: str) -> str:
        """A set command: expects `OK` (or `OK,...`), raises on `ERR,...`."""
        resp = self._exchange(line)
        if resp.startswith("ERR,"):
            code, msg = self._parse_err(resp)
            raise LSA31Error(f"instrument error {code}: {msg}")
        if not resp.startswith("OK"):
            raise LSA31Error(f"unexpected response to {line!r}: {resp!r}")
        return resp

    @staticmethod
    def _parse_err(resp: str) -> tuple[int, str]:
        parts = resp.split(",", 2)             # ERR,<code>,"<message>"
        try:
            code = int(parts[1])
        except (IndexError, ValueError):
            code = -1
        msg = parts[2].strip().strip('"') if len(parts) > 2 else ""
        return code, msg

    # -- identity / housekeeping ---------------------------------------------- #
    def idn(self) -> str:
        return self.query("*IDN?")

    def clear_status(self) -> None:
        self.command("*CLS")

    def error(self) -> tuple[int, str]:
        """Read + clear the last-error slot -> (code, message)."""
        raw = self.query("SYST:ERR?")
        code, _, msg = raw.partition(",")
        try:
            return int(code), msg.strip().strip('"')
        except ValueError as exc:
            raise LSA31Error(f"unparseable SYST:ERR? response {raw!r}") from exc

    # -- measurement ----------------------------------------------------------- #
    def meas(self) -> "Meas":
        """All channels in ONE acquisition instant (manual §6.2 — the
        recommended polling command)."""
        raw = self.query("MEAS?")
        f = raw.split(",")
        if len(f) != 6:
            raise LSA31Error(f"malformed MEAS? response {raw!r}")
        try:
            return Meas(current=float(f[0]), pressure=float(f[1]),
                        voltage=float(f[2]), temperature=float(f[3]),
                        battery=float(f[4]), status=int(f[5], 16))
        except ValueError as exc:
            raise LSA31Error(f"malformed MEAS? response {raw!r}") from exc

    # -- high voltage ----------------------------------------------------------- #
    def output(self, on: bool) -> None:
        """Enable/disable the HV output. Raises LSA31Error code 4 when the
        instrument REFUSES (e.g. battery critical) — never swallow that."""
        self.command("OUTP ON" if on else "OUTP OFF")

    def get_output(self) -> bool:
        return self.query("OUTP?").strip().startswith("1")

    def self_test(self) -> int:
        """*TST?: 0, or the failure bit field (TST_* constants, manual §6.1)."""
        raw = self.query("*TST?")
        try:
            return int(raw)
        except ValueError as exc:
            raise LSA31Error(f"unparseable *TST? response {raw!r}") from exc

    # -- configuration ----------------------------------------------------------- #
    # CONF:* change the instrument's RAM only; store() (CAL:STOR) makes them survive a
    # power cycle, and persist_*() do both and read the value back.
    def set_sensitivity(self, mbar_per_a: float) -> float:
        """Set the pump sensitivity in RAM -> the value as sent (rounded to SENS_DIGITS
        significant digits). Raises LSA31Error, before sending, for a value that is not
        finite and > 0 or does not fit the command line (_sens_arg)."""
        text = _sens_arg(mbar_per_a)
        self.command(_SENS_CMD + text)
        return float(text)

    def get_sensitivity(self) -> float:
        """The pump sensitivity in use (mbar/A); 0 (or less) means none is set and the
        instrument reports the pressure as nan."""
        raw = self.query("CONF:PUMP:SENS?")
        try:
            return float(raw)
        except ValueError as exc:
            raise LSA31Error(f"unparseable CONF:PUMP:SENS? response {raw!r}") from exc

    def set_filter(self, n: int) -> None:
        """Set the averaging window in RAM; the instrument refuses n outside 1..16
        (ERR,3, raised)."""
        self.command(f"CONF:FILT {int(n)}")

    def get_filter(self) -> int:
        raw = self.query("CONF:FILT?")
        try:
            return int(raw)
        except ValueError as exc:
            raise LSA31Error(f"unparseable CONF:FILT? response {raw!r}") from exc

    def cal_record(self) -> dict[str, str]:
        """The instrument's RAM record (CAL?) as a dict (parse_cal_record)."""
        return parse_cal_record(self.query("CAL?"))

    def store(self) -> None:
        """Commit the instrument's RAM record to its EEPROM (CAL:STOR), so the settings
        survive a power cycle.

        CAL:STOR writes the WHOLE record from RAM (identity, the current calibration
        and its fit statistics, HV gain, calibration date/reference, pump sensitivity
        and reference, filter window) and always answers OK. So it first reads CAL?
        and refuses, writing nothing (LSA31NotStored), when that record holds the
        factory defaults (cal_record_is_default): the unit then has lost its
        calibration (a blank or corrupt record at power-on, or CAL:DEF), and storing
        would write the defaults over the EEPROM copy and make the loss permanent.
        After the commit, *TST? must report the stored record intact (bit 1 clear)."""
        rec = self.cal_record()
        if cal_record_is_default(rec):
            raise LSA31NotStored(
                "not stored to the instrument's EEPROM: its calibration record holds the "
                f"factory defaults (current-channel sens={rec.get('sens')}, "
                f"offset={rec.get('offset')}, date={rec.get('date') or 'none'}), so "
                "storing would overwrite the stored calibration with them. The setting "
                "is applied until the instrument is switched off; have the unit "
                "recalibrated, then set it again")
        self.command("CAL:STOR")
        if self.self_test() & TST_CAL_CORRUPT:
            raise LSA31Error("CAL:STOR answered OK but the stored calibration record "
                             "fails its check (*TST? bit 1): the EEPROM copy is corrupt")

    def persist_sensitivity(self, mbar_per_a: float) -> float:
        """Set the pump sensitivity, store it (store()) and read it back -> the value
        the instrument now holds. Raises LSA31NotStored when the store is refused (the
        value is then live in RAM only) and LSA31Error when the read-back value is not
        the one sent."""
        sent = self.set_sensitivity(mbar_per_a)
        self.store()
        got = self.get_sensitivity()
        if not math.isclose(got, sent, rel_tol=1e-5):
            raise LSA31Error(f"pump sensitivity reads back {got:g} mbar/A, not the "
                             f"{sent:g} just set and stored")
        return got

    def persist_filter(self, n: int) -> int:
        """Set the averaging window, store it (store()) and read it back -> the window
        the instrument now holds (raises like persist_sensitivity)."""
        n = int(n)
        self.set_filter(n)
        self.store()
        got = self.get_filter()
        if got != n:
            raise LSA31Error(f"averaging window reads back {got}, not the {n} just "
                             "set and stored")
        return got


@dataclass(frozen=True)
class Meas:
    """One MEAS? line — all channels share the acquisition instant."""
    current: float       # A
    pressure: float      # mbar (nan while no pump sensitivity > 0 is set)
    voltage: float       # V
    temperature: float   # °C (nan when no sensor is fitted)
    battery: float       # V
    status: int          # §5.3 bit field


# --------------------------------------------------------------------------- #
#  Discovery
# --------------------------------------------------------------------------- #
@dataclass
class ProbeResult:
    port: str
    serial: str = ""
    firmware: str = ""


def _parse_idn(idn: str) -> Optional[tuple[str, str]]:
    """('<serial>','<fw>') from an LSA3.1 *IDN?, else None."""
    parts = [p.strip() for p in idn.split(",")]
    if len(parts) < 4 or parts[0].upper() != "FERROVAC" or parts[1] != "LSA3.1":
        return None
    return parts[2], parts[3]


def probe_port(port: str) -> Optional[ProbeResult]:
    """Identify an LSA3.1 on a port; opens, identifies, and *closes*. None when it is
    not one; a failure that says the port is busy (``port_busy``) raises instead, so
    discovery caches no verdict."""
    if not HAVE_SERIAL:
        return None
    lsa = LSA31(port, timeout=1.0)
    try:
        parsed = open_and_identify(lsa, _parse_idn, attempts=2)   # open+warm-up+retried *IDN? (#9)
        if parsed is None:
            return None
        sn, fw = parsed
        return ProbeResult(port=port, serial=sn, firmware=fw)
    except Exception as exc:
        if port_busy(exc):
            raise                              # held by someone else: no verdict yet
        return None
    finally:
        lsa.close()                            # safe no-op if open() itself failed


# --------------------------------------------------------------------------- #
#  ferroDAC device wrapper
# --------------------------------------------------------------------------- #
def _sens_text(mbar_per_a: float) -> str:
    """The pump-sensitivity option's text for the instrument's value: empty while no
    pump is paired (the firmware's 0, or anything not > 0), else the value."""
    if not math.isfinite(mbar_per_a) or mbar_per_a <= 0:
        return ""
    return f"{mbar_per_a:g}"


_Num = TypeVar("_Num", int, float)


def _option_number(text: str, what: str, cast: Callable[[str], _Num]) -> _Num:
    """``cast(text)``, or LSA31Error naming the option."""
    try:
        return cast(text)
    except ValueError as exc:
        noun = "a whole number" if cast is int else "a number"
        raise LSA31Error(f"{what}: {text!r} is not {noun}") from exc


class LSA31Device(BaseDevice):
    driver = "lsa31"
    discoverable = True

    _cache: dict = {}                # port -> ProbeResult | None
    _active_ports = PORTS_IN_USE     # shared serial arbiter (see keithley6221)
    _cls_lock = SERIAL_LOCK

    def __init__(self, probe: ProbeResult):
        self._probe = probe
        self._port = probe.port
        sources = [
            Source(id="current", name="Pump current", unit="A",
                   modality=Modality.SCALAR, prefer_log=True),
            Source(id="pressure", name="Pressure", unit="mbar",
                   modality=Modality.SCALAR, prefer_log=True),
            Source(id="hv", name="High voltage", unit="V",
                   modality=Modality.SCALAR),
            Source(id="temp", name="Temperature", unit="°C",
                   modality=Modality.SCALAR),
            Source(id="vbat", name="Battery", unit="V",
                   modality=Modality.SCALAR),
        ]
        sinks = [
            # Safety-relevant: OUTP answers synchronously (OK / ERR,4-refused),
            # and a refusal RAISES so the UI never shows a state the instrument
            # declined (the QMS-filament lesson from the 2026-07 audit).
            Sink(id="hv_enable", name="HV output", kind=SinkKind.TOGGLE,
                 value=False),
        ]
        options = [
            # Both are applied, stored to the instrument's EEPROM (CAL:STOR) and read
            # back (_on_option); they show the instrument's value, the sensitivity
            # empty while no pump is paired (pressure is nan until then). The
            # sensitivity is checked here (finite, > 0: the firmware takes any
            # number), the window by the instrument (1..16, else ERR,3).
            Option("pump_sens", "Pump sensitivity (mbar/A)", kind="text"),
            Option("filter", "Averaging window (1–16)", kind="text"),
        ]
        super().__init__(
            instance_id=f"lsa31:{probe.serial or probe.port}",
            name="LSA3.1 Ion Pump",
            interface=Interface(kind="usb-cdc",
                                params={"port": probe.port, "baud": BAUD}),
            sources=sources,
            sinks=sinks,
            options=options,
            rate=RateControl(mode=RateMode.SETTABLE, native_hz=2.0,
                             default_hz=1.0, min_hz=0.1, max_hz=5.0),
            primary_source="pressure",
            hardware_id=f"LSA31:{probe.serial or probe.port}",
            model="LSA3.1 Ion-Pump HV Controller",
            manufacturer="Ferrovac",
        )
        self._firmware = probe.firmware or None
        self._lsa: Optional[LSA31] = None
        self._port_claim = PortClaim(probe.port)   # held while connected (arbiter)
        # one MEAS? serves all five sources of a poll cycle (shared instant —
        # the manual's recommended polling model): cache one parsed line and
        # serve every _read within the same half-cycle from it.
        self._meas: Optional[Meas] = None
        self._meas_at = 0.0

    # -- discovery -------------------------------------------------------------- #
    @classmethod
    def discover(cls):
        if not HAVE_SERIAL:
            return []
        present = {p.device for p in discovery_ports()}
        with cls._cls_lock:
            for p in [p for p in cls._cache if p not in present]:
                del cls._cache[p]
            to_probe = [p for p in present
                        if p not in cls._cache and p not in cls._active_ports]
        for p in to_probe:                            # slow work outside the lock, under a claim
            ran, res = probe_claimed(p, probe_port, who=cls.driver)
            if not ran:
                continue                              # claimed or busy: no verdict, next pass
            with cls._cls_lock:
                if p not in cls._active_ports:
                    cls._cache[p] = res
        with cls._cls_lock:
            results = [r for r in cls._cache.values() if r is not None]
        return [cls(r) for r in results]

    # -- lifecycle -------------------------------------------------------------- #
    def _connect(self) -> None:
        if not HAVE_SERIAL:
            raise RuntimeError("pyserial not available")
        if self._lsa is not None:                 # reconnect without leak
            try:
                self._lsa.close()
            finally:
                self._lsa = None
        # claim before opening (waits for a discovery probe in flight); kept while
        # connected, released if the connect fails
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        lsa = LSA31(self._port)
        try:
            parsed = open_and_identify(lsa, _parse_idn)   # open+warm-up+retried *IDN? (#9)
            if parsed is None:
                raise RuntimeError("not an LSA3.1 on this port")
            self._firmware = parsed[1]
            lsa.clear_status()                    # drop a stale error slot
            # Seed sink/option values from the REAL instrument state (least
            # surprise — the tpg256a/keithley convention). No reset: a running
            # pump keeps pumping; we show the truth.
            self._sink_values["hv_enable"] = lsa.get_output()
            try:
                self._option_values["pump_sens"] = _sens_text(lsa.get_sensitivity())
            except LSA31Error:                    # the query failed: show no guess
                self._option_values["pump_sens"] = ""
            try:
                self._option_values["filter"] = str(lsa.get_filter())
            except LSA31Error:                    # the query failed: keep the last value
                pass
        except BaseException:
            try:
                lsa.close()
            finally:
                self._port_claim.release()
            raise
        self._lsa = lsa
        with type(self)._cls_lock:
            type(self)._cache.pop(self._port, None)

    def _disconnect(self) -> None:
        # Leave the HV state as the operator set it: this instrument's JOB is
        # to keep a portable chamber pumped unattended — an implicit off on
        # disconnect would vent-risk the experiment, not make it safer.
        with self._io_lock:
            if self._lsa is not None:
                self._lsa.close()
                self._lsa = None
            self._meas = None
        self._port_claim.release()

    # -- data plane -------------------------------------------------------------- #
    def _fresh_meas(self) -> Optional[Meas]:
        """The poll cycle's shared MEAS? line: re-query at most once per
        half-period, so one serial transaction feeds all five sources with a
        single acquisition instant (io_lock held by the caller)."""
        now = time.monotonic()
        max_age = 0.5 / max(self._rate_hz or 1.0, 1e-3)
        if self._meas is None or (now - self._meas_at) > max_age:
            self._meas = self._lsa.meas()
            self._meas_at = now
            on = bool(self._meas.status & ST_HV_ON)   # readback: reflect the REAL HV
            if self._sink_values.get("hv_enable") != on:   # state, even if toggled on
                self._sink_values["hv_enable"] = on        # the front panel (not by us)
                self._mark_sink_dirty()                    # → app re-announces the descriptor
        return self._meas

    def _read(self, source: Source):
        with self._io_lock:
            if self._lsa is None:
                return math.nan, 1
            try:
                m = self._fresh_meas()
            except Exception:
                self._meas = None
                return math.nan, 1
        st = m.status
        if source.id == "current":
            if st & (ST_OVERLOAD | ST_UNDERRANGE):
                return math.nan, 1                # out of range → not a measurement
            return m.current, 0
        if source.id == "pressure":
            if st & (ST_OVERLOAD | ST_UNDERRANGE):
                return math.nan, 1                # derived from an invalid current
            return m.pressure, 0                  # nan until sensitivity is set
        if source.id == "hv":
            return m.voltage, 0
        if source.id == "temp":
            if st & ST_NO_TSENS:
                return math.nan, 1
            return m.temperature, 0
        if source.id == "vbat":
            return m.battery, 0                   # low/critical are warnings, data valid
        return math.nan, 1

    # -- control -------------------------------------------------------------- #
    def _write(self, sink: Sink, value) -> None:
        with self._io_lock:
            if self._lsa is None:
                raise RuntimeError("LSA3.1 link is down")
            if sink.id == "hv_enable":
                # LSA31.output raises on ERR,4 (refused — e.g. battery critical),
                # so a declined enable NEVER silently looks accepted.
                self._lsa.output(bool(value))
            else:
                raise RuntimeError(f"unknown sink {sink.id!r}")

    def set_option(self, key: str, value) -> None:
        """BaseDevice.set_option, and after a set that failed the option is read back
        from the instrument: BaseDevice puts the value from before the attempt back,
        but the instrument may hold another one (a set whose store was refused is live
        in RAM, a read-back mismatch left a third value)."""
        try:
            super().set_option(key, value)
        except Exception:
            self._resync_option(key)
            raise

    def _resync_option(self, key: str) -> None:
        """Show the instrument's value of option ``key`` (kept as is when the link
        cannot tell)."""
        with self._io_lock:
            lsa = self._lsa
            if lsa is None:
                return
            try:
                if key == "pump_sens":
                    self._option_values[key] = _sens_text(lsa.get_sensitivity())
                elif key == "filter":
                    self._option_values[key] = str(lsa.get_filter())
            except LSA31Error:                    # the link failed too: keep the value
                return

    def _on_option(self, key: str, value) -> None:
        """Apply, store (EEPROM) and read back a setting (LSA31.persist_*); the option
        then shows the value read back. Empty text leaves the instrument alone."""
        with self._io_lock:
            lsa = self._lsa
            if lsa is None:
                raise RuntimeError("LSA3.1 link is down")
            text = str(value).strip()
            if not text:
                return
            if key == "pump_sens":
                v = _option_number(text, "pump sensitivity", float)
                if v == 0 and not _sens_text(lsa.get_sensitivity()):
                    # a saved "0" (how an unpaired pump showed before) on a unit that
                    # still has none: nothing to set or store
                    self._option_values[key] = ""
                    return
                self._option_values[key] = _sens_text(lsa.persist_sensitivity(v))
            elif key == "filter":
                n = _option_number(text, "averaging window", int)
                self._option_values[key] = str(lsa.persist_filter(n))
