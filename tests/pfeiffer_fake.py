"""In-memory Pfeiffer serial instruments for the TPG 256 A and QMS 200 suites.

No captured frames exist for either instrument, so these model the wire protocol
the drivers implement (and nothing they do not rely on):

- ``FakeLineSerial``: the slice of ``serial.Serial`` the line-oriented drivers
  touch (write / flush / read_until / reset_input_buffer / close / is_open) over an
  in-memory receive buffer, plus the fault hooks. Protocol-free, so a suite with a
  different framing (the LSC's) can subclass it and answer in ``_answer``.
- ``FakePfeifferSerial``: the Pfeiffer ACK/NAK + ENQ cycle on top of it, driven by
  a responder (an instrument model) that turns each mnemonic into a data line.
- ``TPGResponder``: a MaxiGauge (TID / UNI / PNR / SEN / PRn).
- ``QMSResponder``: a Prisma QMS 200 (SQA, scan setup with read-back, filament /
  SEM controls, and the CRU ,2 -> MBH -> MDB sweep state machine).
- ``FakePort``: a stand-in for a driver's ``_open_serial(port, baud, timeout)``.

Wire it in with ``monkeypatch.setattr(mod, "_open_serial", FakePort(fake))``, or
hand a device ``mod._Link(fake, port, baud)`` directly. Import with
``from pfeiffer_fake import ...`` (pytest's default import mode puts tests/ on
sys.path). Time: pass a ``clock`` (e.g. ``faults.FakeClock``) and a ``tick`` to
make every host write cost line time on that clock.
"""

from __future__ import annotations

import math
import re
import threading
from typing import Callable, Iterable, Optional

ETX = b"\x03"
ENQ = b"\x05"
ACK = b"\x06"
NAK = b"\x15"
CR = b"\r"
LF = b"\n"
CRLF = CR + LF

# --------------------------------------------------------------------------- #
#  Transport
# --------------------------------------------------------------------------- #
class FakeLineSerial:
    """A serial port whose far end is ``_answer``.

    A host ``write`` is answered at once: the frames ``_answer`` returns land in
    the receive buffer. ``read_until(expected)`` returns everything up to and
    including ``expected``, or, when no ``expected`` is buffered, whatever is there
    (``b""`` when nothing is): pyserial's behaviour when its read times out.

    Fault hooks, armed before the exchange they should hit:

    - ``drop_next_reply(n=1)``: the device misses the next ``n`` host lines. They
      are logged by the subclass but never answered and change no state, so the
      host's read times out with ``b""``.
    - ``inject(line)``: an unsolicited frame lands in the receive buffer now (CR LF
      is appended unless the line already ends in LF).
    - ``fragment_next(n, skip=0)``: the reply frame after the next ``skip`` frames
      is cut after ``n`` bytes. The read that meets it times out holding only those
      bytes; the rest arrives just after that read returns.

    ``raw`` logs every host write as bytes and ``resets`` counts
    ``reset_input_buffer`` calls. When ``clock`` is set, each host write advances
    it by ``tick`` seconds (both are plain attributes, settable mid-test).
    Thread-safe, so a reader thread may share it.
    """

    def __init__(self, *, clock=None, tick: float = 0.0):
        self.is_open = True
        self.raw: list[bytes] = []
        self.resets = 0
        self.clock = clock
        self.tick = float(tick)
        self._rx = bytearray()
        self._late = bytearray()
        self._drop = 0
        self._frag: Optional[list] = None          # [n, frames still to skip]
        self._lock = threading.RLock()

    # -- hooks ----------------------------------------------------------------
    def drop_next_reply(self, n: int = 1) -> None:
        with self._lock:
            self._drop += int(n)

    def inject(self, line) -> None:
        data = line.encode("ascii") if isinstance(line, str) else bytes(line)
        if not data.endswith(LF):
            data += CRLF
        with self._lock:
            self._rx += data

    def fragment_next(self, n: int, skip: int = 0) -> None:
        with self._lock:
            self._frag = [int(n), int(skip)]

    # -- for subclasses -------------------------------------------------------
    def _answer(self, data: bytes) -> list:
        """Answer one host write with a list of complete frames (bytes)."""
        raise NotImplementedError

    def _take_drop(self) -> bool:
        """True (and consumes one) if the device should miss this host line."""
        if self._drop > 0:
            self._drop -= 1
            return True
        return False

    def _queue(self, frame: bytes) -> None:
        if self._frag is not None:
            n, skip = self._frag
            if skip > 0:
                self._frag[1] -= 1
            else:
                self._frag = None
                self._rx += frame[:n]
                self._late += frame[n:]
                return
        self._rx += frame

    # -- the pyserial surface ---------------------------------------------------
    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._rx)

    def write(self, data) -> int:
        data = bytes(data)
        with self._lock:
            if not self.is_open:
                raise OSError("write to a closed port")
            self.raw.append(data)
            if self.clock is not None and self.tick:
                self.clock.advance(self.tick)
            for frame in self._answer(data):
                self._queue(frame)
        return len(data)

    def flush(self) -> None:
        pass

    def read_until(self, expected: bytes = LF, size=None) -> bytes:
        with self._lock:
            if not self.is_open:
                raise OSError("read from a closed port")
            idx = self._rx.find(expected)
            end = len(self._rx) if idx < 0 else idx + len(expected)
            if size is not None:
                end = min(end, int(size))
            out = bytes(self._rx[:end])
            del self._rx[:end]
            if self._late:                      # the rest of a cut frame lands now
                self._rx += self._late
                self._late.clear()
            return out

    def reset_input_buffer(self) -> None:
        with self._lock:
            self.resets += 1
            self._rx.clear()

    def close(self) -> None:
        self.is_open = False


class MuteSerial(FakeLineSerial):
    """An open port with nothing (or nothing that speaks this protocol) behind it:
    every read times out."""

    def _answer(self, data: bytes) -> list:
        return []


class FakePfeifferSerial(FakeLineSerial):
    """A Pfeiffer instrument on the far end of the line::

        host -> "MNEMONIC[,params]" CR [LF]   device -> ACK CR LF  (NAK CR LF if refused)
        host -> ENQ                           device -> "data" CR LF
        host -> ETX                           (ignored: it only clears the device input)

    ``responder(mnemonic)`` returns the data line the following ENQ fetches, or
    ``None`` to refuse the command with a NAK. ``sent`` logs every mnemonic
    received (terminators stripped, ENQ/ETX excluded), ``enquiries`` counts ENQs and
    ``pending`` is the data line an ENQ would fetch now; a new command replaces it
    and an ENQ with nothing pending gets no answer.
    """

    def __init__(self, responder: Callable[[str], Optional[str]], *,
                 clock=None, tick: float = 0.0):
        super().__init__(clock=clock, tick=tick)
        self.responder = responder
        self.sent: list[str] = []
        self.enquiries = 0
        self.pending: Optional[str] = None

    def _answer(self, data: bytes) -> list:
        if data == ETX:
            return []
        if data == ENQ:
            self.enquiries += 1
            if self._take_drop():
                return []
            line, self.pending = self.pending, None
            return [] if line is None else [line.encode("ascii") + CRLF]
        mnemonic = data.decode("ascii", "replace").rstrip("\r\n")
        self.sent.append(mnemonic)
        self.pending = None
        if self._take_drop():
            return []
        line = self.responder(mnemonic)
        if line is None:
            return [NAK + CRLF]
        self.pending = line
        return [ACK + CRLF]


class FakePort:
    """A patchable ``_open_serial(port, baud, timeout=...)``.

    Hands out ``fake`` (re-opened) when the host opens it at ``baud`` (``None``: any
    baud) and a ``MuteSerial`` at any other rate, the way a wrong baud rate leaves
    the host hearing nothing it can parse. ``opens`` logs every ``(port, baud)``
    attempt; set ``fail = True`` to make opening raise, as for an unplugged port, or
    to an exception instance to raise that (e.g. ``winserial_fake.access_denied``).
    """

    def __init__(self, fake: FakeLineSerial, baud: Optional[int] = None):
        self.fake = fake
        self.baud = baud
        self.fail: "bool | BaseException" = False
        self.opens: list = []

    def __call__(self, port: str, baud: int, timeout: float = 0.6):
        self.opens.append((port, baud))
        if isinstance(self.fail, BaseException):
            raise self.fail
        if self.fail:
            raise OSError(f"could not open port {port!r}")
        if self.baud is not None and baud != self.baud:
            return MuteSerial()
        self.fake.is_open = True
        return self.fake


# --------------------------------------------------------------------------- #
#  Instrument models
# --------------------------------------------------------------------------- #
class PfeifferResponder:
    """Base for the instrument models: ``__call__(mnemonic)`` gives the data line
    (``None`` = NAK).

    A pattern matches a command exactly (``"PR1"``, ``"FIE ,0"``, ``"MDB"``), or by
    prefix when it ends in ``*`` (``"SEN,*"``, ``"FIE*"``).
    ``fail_next(pattern, n=1)`` NAKs the next ``n`` matching commands without
    running them. ``after(pattern, nth, fn)`` calls ``fn()`` right after the
    ``nth`` matching command has been answered (counted from when the trigger is
    armed), e.g. to queue a control write mid-sweep.
    """

    def __init__(self):
        self._fail: dict = {}
        self._after: list = []

    @staticmethod
    def matches(pattern: str, mnemonic: str) -> bool:
        if pattern.endswith("*"):
            return mnemonic.startswith(pattern[:-1])
        return mnemonic == pattern

    def fail_next(self, pattern: str, n: int = 1) -> None:
        self._fail[pattern] = self._fail.get(pattern, 0) + int(n)

    def after(self, pattern: str, nth: int, fn: Callable[[], None]) -> None:
        self._after.append([pattern, int(nth), fn])

    def __call__(self, mnemonic: str) -> Optional[str]:
        for pattern, left in self._fail.items():
            if left > 0 and self.matches(pattern, mnemonic):
                self._fail[pattern] = left - 1
                return None
        line = self.answer(mnemonic)
        for trig in list(self._after):
            if self.matches(trig[0], mnemonic):
                trig[1] -= 1
                if trig[1] <= 0:
                    self._after.remove(trig)
                    trig[2]()
        return line

    def answer(self, mnemonic: str) -> Optional[str]:
        raise NotImplementedError


class TPGResponder(PfeifferResponder):
    """A MaxiGauge TPG 256 A.

    ``idents``: the six TID tokens. ``unit``: the UNI code (0 mbar, 1 Torr, 2 Pa).
    ``states``: the six SEN states (0 cannot switch, 1 off, 2 on); ``SEN,a,..,f``
    applies 1/2 requests to switchable channels and answers the new states.
    ``readings``: channel -> (status, value) answered by ``PRn`` as
    ``"status,value"``. The status is the manual's (BG 805 186 BE p.87): 0 a
    measurement, 1 underrange, 2 overrange, 3 sensor error, 4 sensor off,
    5 no sensor, 6 identification error.
    """

    def __init__(self, idents=("TPR", "IKR9", "noSen", "CMR", "PKR", "noIdent"),
                 unit: int = 0, firmware: str = "010300",
                 states=(0, 1, 0, 0, 2, 0), readings: Optional[dict] = None):
        super().__init__()
        self.idents = list(idents)
        self.unit = unit
        self.firmware = firmware
        self.states = list(states)
        self.readings = {ch: (0, 8.4e-07) for ch in range(1, 7)}
        self.readings.update(readings or {})

    def answer(self, mnemonic: str) -> Optional[str]:
        if mnemonic == "TID":
            return ",".join(self.idents)
        if mnemonic == "UNI":
            return str(self.unit)
        if mnemonic == "PNR":
            return self.firmware
        if mnemonic == "SEN":
            return ",".join(str(s) for s in self.states)
        if mnemonic.startswith("SEN,"):
            req = mnemonic[4:].split(",")
            if len(req) != 6:
                return None
            for i, r in enumerate(req):
                if self.states[i] != 0 and r in ("1", "2"):
                    self.states[i] = int(r)
            return ",".join(str(s) for s in self.states)
        m = re.fullmatch(r"PR([1-6])", mnemonic)
        if m:
            status, value = self.readings[int(m.group(1))]
            return f"{status},{value:.4E}"
        return None


# Points per amu for each resolution (MST) code, per the QMG step encoding.
QMS_PPA = {0: 64, 1: 32, 2: 16, 3: 8}
QMS_BASELINE = 1.003e-11
QMS_PEAKS = {18: 4.0e-09, 28: 2.0e-08}        # H2O and N2, in A


def qms_default_spectrum(mass: float) -> float:
    """A 1.003e-11 A baseline with narrow (sigma 0.1 u) peaks at 18 and 28 u."""
    return QMS_BASELINE + sum(
        h * math.exp(-0.5 * ((mass - m) / 0.1) ** 2) for m, h in QMS_PEAKS.items())


class QMSResponder(PfeifferResponder):
    """A Prisma QMS 200 in ASCII control mode.

    ``SQA`` answers ``analyzer``. ``KEY ,v`` stores an integer setting and answers
    it; a bare ``KEY`` reads it back: ``MFM`` as a float (``'1.00'``), ``MWI``
    signed (``'+49'``), ``SEM`` as ``'on,hv'``. ``MST`` is clamped to
    ``[min_mst, 3]`` the way the unit refuses its finest code.

    ``CRU ,2`` starts a sweep of ``MWI * ppa(MST) + 1`` points from ``MFM`` (or of
    ``points`` points when set: the real unit's count can differ from that formula,
    e.g. 1568 rather than 1569 over 1-50 u at MST 1). Every
    ``MBH`` lets ``per_poll`` more points be measured and answers
    ``'done,0,0,avail'``: done flips to 1 once all are measured, avail counts the
    measured points not yet read. Every ``MDB`` returns the next point as
    ``'+1.00300E-11'`` (``spectrum(mass)``), or a NAK when none is buffered.

    Faults: ``stray_every=k`` makes every k-th MDB answer the stray frame
    ``'3,4,10'`` without consuming a point; ``nak_mdb_at`` (an int or a collection
    of 1-based MDB command numbers) NAKs those MDB commands; ``stall_after=k``
    stops measuring after k points while done stays 0.
    """

    STRAY = "3,4,10"

    def __init__(self, analyzer: int = 4, *, spectrum=qms_default_spectrum,
                 per_poll: int = 400, points: Optional[int] = None,
                 stray_every: int = 0,
                 nak_mdb_at: Iterable[int] | int = (),
                 stall_after: Optional[int] = None, min_mst: int = 1):
        super().__init__()
        self.analyzer = analyzer
        self.spectrum = spectrum
        self.per_poll = int(per_poll)
        self.points = points
        self.stray_every = int(stray_every)
        self.nak_mdb_at = ({nak_mdb_at} if isinstance(nak_mdb_at, int)
                           else set(nak_mdb_at))
        self.stall_after = stall_after
        self.min_mst = min_mst
        self.settings = {"CMO": 0, "CYM": 0, "SMC": 0, "MMO": 0, "MRE": 1,
                         "MST": 2, "MSD": 9, "MFM": 1, "MWI": 49,
                         "AMO": 1, "ARL": -11, "ARA": -9,
                         "FIE": 0, "SEM": 0, "SDT": 0, "SHV": 900}
        self.sweeps = 0            # CRU ,2 count
        self.mdb_commands = 0      # MDB commands that reached the model
        self.mdb_answers = 0       # MDB commands answered (values and strays)
        self.total = 0             # points in the current sweep
        self.measured = 0
        self.read = 0

    # -- the sweep -------------------------------------------------------------
    @property
    def ppa(self) -> int:
        return QMS_PPA[self.settings["MST"]]

    @property
    def sweep_len(self) -> int:
        """Points in one sweep of the current scan setup."""
        if self.points is not None:
            return int(self.points)
        return self.settings["MWI"] * self.ppa + 1

    def mass(self, i: int) -> float:
        return self.settings["MFM"] + i / self.ppa

    def frame(self, i: int) -> str:
        """The MDB frame for point ``i`` of the current scan setup."""
        return f"{self.spectrum(self.mass(i)):+.5E}"

    def sweep_values(self) -> list:
        """Every point of one full sweep as the host parses it off the wire."""
        return [float(self.frame(i)) for i in range(self.sweep_len)]

    def _header(self) -> str:
        cap = self.total if self.stall_after is None else min(self.total,
                                                              self.stall_after)
        self.measured = min(cap, self.measured + self.per_poll)
        done = 1 if self.total and self.measured >= self.total else 0
        return f"{done},0,0,{self.measured - self.read}"

    def _next_point(self) -> Optional[str]:
        self.mdb_commands += 1
        if self.mdb_commands in self.nak_mdb_at:
            return None
        if self.read >= self.measured:
            return None
        self.mdb_answers += 1
        if self.stray_every and self.mdb_answers % self.stray_every == 0:
            return self.STRAY
        line = self.frame(self.read)
        self.read += 1
        return line

    # -- settings ----------------------------------------------------------------
    def _get(self, key: str) -> str:
        v = self.settings[key]
        if key == "MFM":
            return f"{v:.2f}"
        if key == "MWI":
            return f"{v:+d}"
        if key == "SEM":
            return f"{v},{self.settings['SHV'] if v else 0}"
        return str(v)

    def answer(self, mnemonic: str) -> Optional[str]:
        if mnemonic == "SQA":
            return str(self.analyzer)
        if mnemonic == "CRU ,2":
            self.sweeps += 1
            self.total = self.sweep_len
            self.measured = self.read = 0
            return "2"
        if mnemonic == "MBH":
            return self._header()
        if mnemonic == "MDB":
            return self._next_point()
        if " ," in mnemonic:
            key, _, val = mnemonic.partition(" ,")
            if key not in self.settings:
                return None
            try:
                v = int(val)
            except ValueError:
                return None
            if key == "MST":
                v = max(self.min_mst, min(3, v))
            self.settings[key] = v
            return self._get(key)
        if mnemonic in self.settings:
            return self._get(mnemonic)
        return None
