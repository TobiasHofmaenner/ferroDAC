"""Shared serial open + identify handshake (DESIGN §21.1 — device robustness, issue #9),
and the terminator-checked line read (``read_line``).

A serial driver's FIRST bytes on the wire after opening the port are its identify query
(``*IDN?``), sent single-shot with no warm-up and no retry — so the first connect is
fragile and a single corrupted ``*IDN?`` fails the whole activation (``remove + re-add``
then works). Two things corrupt that first command, and a plain ``reset_input_buffer()``
handles neither because it clears only the HOST rx queue, not the instrument's line parser:

  1. a first-write-after-open FTDI/CDC transient mangles the first bytes → ``unknown command``;
  2. a PARTIAL LINE left in the DEVICE's parser by a prior/aborted session gets glued onto
     the fresh ``*IDN?`` → the instrument sees ``<junk>*IDN?`` → ``unknown command``.

``open_and_identify`` folds a warm-up (a lone terminator that flushes the device parser) plus
a bounded retry into ONE helper both serial drivers use from ``probe_port`` AND ``_connect``,
so discovery and activation are equally hardened.

``read_line`` is the line read every line-oriented driver (TPG 256 A, QMS 200, Keithley 6221,
LSA3.1) uses for a reply: pyserial's ``read_until`` returns whatever arrived when its timeout
fires, terminator or not, so a line cut mid-transfer would otherwise parse as a value
('0,1.2345E-0' → 1.2345 mbar). It raises ``TruncatedLine`` for such a fragment instead.

``port_busy`` tells "something else holds this port" (Windows: Access is denied; POSIX:
EACCES / EBUSY / a failed exclusive lock) apart from "there is no such port" or a protocol
failure: a busy port is retried (discovery's next pass, the manager's connect backoff), never
cached as "not my instrument". ``PortBusy`` is what the arbiter raises when a port stays
claimed (core.serial_arbiter). Qt-free.
"""

from __future__ import annotations

import errno
import sys
import time

TERM = b"\n"
IDENTIFY_ATTEMPTS = 3        # up to N identify tries; the first may be sacrificial


class TruncatedLine(Exception):
    """A serial read timed out MID-LINE: bytes arrived but no terminator. ``fragment`` holds
    them; they are never a complete reply, so a driver maps this to its protocol error."""

    def __init__(self, fragment: bytes):
        super().__init__(f"truncated line (no terminator): {fragment!r}")
        self.fragment = fragment


class PortBusy(OSError):
    """A serial port is held by someone else: claimed in the shared arbiter by a discovery
    probe or another device (core.serial_arbiter), or opened by another program. errno is
    EBUSY, so ``port_busy`` says True and the caller retries rather than giving up."""

    def __init__(self, port: str, detail: str = ""):
        super().__init__(f"{port} is in use" + (f" ({detail})" if detail else ""))
        self.errno = errno.EBUSY
        self.port = port


# The open errors that mean "someone holds the port", by errno: EACCES is what a Windows
# "Access is denied" maps to (and a POSIX permission problem, which the same retry covers
# harmlessly); EBUSY a POSIX "Device or resource busy"; EAGAIN/EWOULDBLOCK a failed flock.
_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK})
_GONE_ERRNOS = frozenset({errno.ENOENT, errno.ENODEV, errno.ENXIO})
# The texts that say the same when there is no errno. pyserial's Windows open raises
# SerialException("could not open port 'COM3': PermissionError(13, 'Access is denied.',
# None, 5)") with errno None, and the 'Access is denied.' part is translated on a
# non-English Windows, so the exception's class name is matched, not the message.
_BUSY_TEXTS = ("PermissionError(", "Could not exclusively lock", "in use")
_GONE_TEXTS = ("FileNotFoundError(", "No such file", "no such port")


def port_busy(exc: BaseException) -> bool:
    """True when ``exc`` (an open or a claim that failed) means the port is held by
    someone else, now: a PermissionError, errno EACCES / EBUSY / EAGAIN, pyserial's
    Windows "could not open port ...: PermissionError(13, ...)" in any language, a
    failed exclusive lock, an "... is in use" (PortBusy). False for a port that does not
    exist (FileNotFoundError, ENOENT, "could not open port ...: FileNotFoundError(...)")
    and for anything else. An exception raised ``from`` another is judged by that cause
    too (an Edwards TransportBusy from a USB EBUSY)."""
    seen = 0
    cur: "BaseException | None" = exc
    while cur is not None and seen < 4:
        seen += 1
        if isinstance(cur, FileNotFoundError):
            return False
        if isinstance(cur, PermissionError):
            return True
        code = getattr(cur, "errno", None)
        if code in _GONE_ERRNOS:
            return False
        if code in _BUSY_ERRNOS:
            return True
        text = str(cur)
        if any(t in text for t in _GONE_TEXTS):
            return False
        if any(t in text for t in _BUSY_TEXTS):
            return True
        cur = cur.__cause__
    return False


def read_line(ser, term: bytes, *, also=(), settle: float = 0.05) -> bytes:
    """Read one reply line from the open ``serial.Serial`` ``ser``: ``ser.read_until(term)``.

    Returns the data when nothing arrived (``b""``: a clean timeout, which the caller reports
    as "no response") or when it ends with ``term`` or with one of the alternative
    terminators in ``also`` (e.g. LF for an instrument configured LF-only). Anything else is a
    line cut by the read timeout: wait ``settle`` s for its tail to land, drop it with a
    host-side ``reset_input_buffer`` (best-effort) so it can't be read as the next reply, and
    raise ``TruncatedLine``."""
    data = ser.read_until(term)
    if not data or data.endswith((term, *also)):
        return data
    if settle > 0:
        time.sleep(settle)                 # let the cut line's tail arrive, then drop it
    try:
        ser.reset_input_buffer()
    except Exception:
        pass
    raise TruncatedLine(data)


def posix_exclusive_kwargs() -> dict:
    """``serial.Serial`` kwargs that ask for an exclusive POSIX open (issue #6): pyserial's
    ``exclusive=True`` takes an ADVISORY ``flock(LOCK_EX | LOCK_NB)`` on the port (not
    TIOCEXCL), so a second opener that also asks for the lock (another ferroDAC, a
    pyserial tool with ``exclusive=True``) fails with "Could not exclusively lock port",
    while a plain ``cat`` / ``screen`` still opens the port. Empty off POSIX, where a
    Windows serial port is exclusive anyway. The LSA3.1 asks for it this way (the LSC and
    edwards_next set ``exclusive`` themselves); the TPG 256 A, QMS 200, Keithley 6221 and
    Modbus drivers do not. Inside ferroDAC it is the serial arbiter's claims
    (core.serial_arbiter) that keep two opens of one port apart, on every OS."""
    if sys.platform.startswith(("linux", "darwin")):
        return {"exclusive": True}
    return {}


def _flush_parser(conn, settle: float) -> None:
    """Write a lone line terminator so the INSTRUMENT's parser terminates + discards any
    partial line left from a prior session (``reset_input_buffer`` can't — it's host-side
    only), let the device consume it, then drop the host rx buffer (its echo / ERR to that
    blank line). Best-effort — the retry loop is the real safety net. Only a terminator is
    ever written, never a side-effecting command."""
    try:
        conn._ser.write(TERM)
        conn._ser.flush()
        time.sleep(settle)                 # let the device consume the terminator
        conn._ser.reset_input_buffer()
    except Exception:
        pass


def open_and_identify(conn, validate, *, attempts: int = IDENTIFY_ATTEMPTS,
                      settle: float = 0.03):
    """Open a pyserial-backed controller and run the warm-up + RETRIED identify handshake
    (issue #9). ``conn`` is a duck-typed LSA31 / LSC controller exposing ``.open()`` (opens
    EXCLUSIVE on POSIX, settles, host-side ``reset_input_buffer``; returns conn or raises),
    ``._ser`` (the open ``serial.Serial``, for the parser flush), ``.idn()`` (issues the
    identify query → the raw reply, may raise on an instrument ERR), and ``.close()``.
    ``validate`` is the driver's module-level ``_parse_idn`` (returns the parsed identity or
    ``None``), so the helper needs no driver-specific identity knowledge.

    Returns the parsed identity from the FIRST accepted reply, or ``None`` if every attempt
    failed. ``open()`` failures PROPAGATE (a busy / absent port is never masked as a
    wrong-device ``None``). The caller owns cleanup (``close``) on both success and ``None`` —
    exactly as the hand-rolled ``open() + first *IDN?`` path it replaces."""
    conn.open()                            # exclusive open + settle + host reset (may raise)
    _flush_parser(conn, settle)            # clear a device-side partial-line leftover
    for _ in range(max(1, int(attempts))):
        try:
            conn._ser.reset_input_buffer() # a FRESH host buffer before THIS attempt — drops a
        except Exception:                  # late flush-ERR or a prior attempt's stale reply
            pass
        try:
            parsed = validate(conn.idn())
        except Exception:                  # instrument ERR / I/O blip → this try was sacrificial
            parsed = None
        if parsed is not None:
            return parsed
    return None
