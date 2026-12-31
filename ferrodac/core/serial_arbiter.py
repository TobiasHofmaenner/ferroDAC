"""Process-global serial-port arbitration (DESIGN §21.1 — device threading).

Every serial driver used to keep its OWN ``_active_ports`` set + class lock, so a
port held open by a TPG was invisible to the Keithley's ``discover()`` — the audit's
"cross-driver serial-port arbitration is inexpressible" gap: two drivers could both
try to open ``/dev/ttyUSB0``. This is the ONE shared registry they now point at, so a
claimed port is off-limits to every driver, not just its own class.

Qt-free (plain threading). A serial driver uses it by class-referencing the shared
lock + set, e.g.::

    from ..core.serial_arbiter import SERIAL_LOCK, PORTS_IN_USE
    class MyDevice(BaseDevice):
        _cls_lock = SERIAL_LOCK
        _active_ports = PORTS_IN_USE

Claims: claim before you open
-----------------------------
On Windows a serial port opens exclusively: a second open, even from the same
process, fails with "Access is denied". So two parts of ferroDAC must never have the
same port open at once, and the open must not race the claim. ``PORTS_IN_USE`` is the
claim set: a port in it is claimed, by a discovery probe for the length of the probe
or by a device for as long as it is connected ("held while connected"). The calls
below work on that one set under ``SERIAL_LOCK``, so a driver that adds to and
discards from ``PORTS_IN_USE`` itself under the lock takes part in the same
arbitration.

* ``try_claim(port)`` claims a free port (False if it is claimed); ``claim(port,
  timeout)`` waits for it, polling every ``CLAIM_POLL_S``, and gives up early when
  ``should_stop()`` says so; ``release(port)`` frees it; ``is_claimed(port)`` asks.
* A **probe** claims, opens, closes and releases, the release in a ``finally``:
  ``probe_claimed(port, probe)`` does exactly that. After the probe it keeps the claim
  ``CLOSE_SETTLE_S`` longer, so the next open (a device connecting, the next driver's
  probe) does not land on a port whose handle Windows / the USB-serial driver is
  still tearing down.
* A **connect** claims BEFORE opening, waiting up to ``CONNECT_CLAIM_WAIT_S`` for a
  probe in flight (``PortClaim.acquire``, raising ``PortBusy`` when it stays
  claimed); it keeps the claim on success and releases it on failure, and its
  disconnect releases it after closing the port (``PortClaim.release``, which also
  settles). A device releases only a claim it holds, so the disconnect of a device
  whose connect failed never frees a probe's claim.
* **discover()** never probes a claimed port, and checks the claim at the moment of
  probing (``try_claim`` inside ``probe_claimed``), not from a list built at the start
  of its sweep: a device that connected meanwhile is left alone.
* An open that fails because the port is busy (``serial_connect.port_busy``: another
  program, or a handle not yet freed) is NOT a verdict: the probe caches nothing and
  the port is probed again on the next pass; a connect that fails so is retried by the
  manager (DeviceManager._connect_and_stream).

A connect goes first
--------------------
No new probe starts on a port somebody wants to connect to (``connect_wanted``):
``claim`` counts as wanting it while it waits, the manager from a connect's first try to
its last, the pauses between them included. The probe in flight is waited for, as it
cannot be stopped. ``probe_claimed`` then says "no verdict", so the drivers that were kept
away look on a later pass. Wanting a port keeps probes off, never another connect: two
devices that want one port are served as before, whoever finds it free first. An active
device whose link is lost wants its port as well, until it is connected again or removed,
the port is gone or a minute is over (``BaseDevice._want_port``).

A found port is left alone
--------------------------
Once a probe has recognised the instrument on a port for sure, the other drivers have
nothing to find there; they used to look all the same, for up to 33 s, and the connect of
the device just offered had to wait for them (2026-12-24: 23 s in the middle, 1 of 30
failed). A driver says what is sure with ``probe_claimed(..., sure=...)``: only evidence
that no other instrument gives. A guess (the Modbus module's: any slave may answer that
read) keeps nobody away, else a wrong one would hide the real instrument. The sure find
of ``who`` stands until

* the port is gone, or its name belongs to another adapter (Windows gives COM5 to the
  next one), as seen by the next port list,
* a device claims the port to connect: whatever is there when it lets go, everybody who
  has not looked yet may look,
* ``who`` itself looks again and does not find it. That also happens on behalf of another
  driver that wants to look, at most every ``FOUND_CHECK_S``: the cable may have been moved
  to another instrument behind the same adapter, which no port list shows.

The kept-away driver caches nothing (no verdict), so nothing is lost when the find ends.
A driver that passes no ``sure`` (an extension's, which need not know any of this) looks
at every free port, as always, and a find of its own keeps nobody away: an extension for
an instrument ferroDAC knows too is offered next to ferroDAC's driver, and the user
chooses. The same goes for an extension's subclass of one of ours, which passes the ``sure``
it inherits: ours give a fixed name as ``who``, not ``cls.driver``, and one name never
keeps itself away. Of two drivers that both pass ``sure``, the first in the order of the
drivers is offered alone.

The claim is advisory and process-wide: it serialises ferroDAC's own opens of a port.
A port another program holds is seen only as a busy open.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, TypeVar

from .serial_connect import PortBusy, port_busy

log = logging.getLogger(__name__)

T = TypeVar("T")

# One re-entrant lock + one set shared by ALL serial drivers. RLock so a driver
# that already holds it (discovery) can call a helper that re-acquires it.
SERIAL_LOCK = threading.RLock()
PORTS_IN_USE: set = set()

CLAIM_POLL_S = 0.05           # how often claim() looks again while a port is claimed
CONNECT_CLAIM_WAIT_S = 3.0    # how long a connect waits for a probe in flight
CLOSE_SETTLE_S = 0.1          # a closed port stays claimed this long before release
# How long a sure find keeps the other drivers away before its own driver has to find the
# instrument again. Below the 30 s after which the LSC, BPG 400 and SDL200 drivers look
# again at a port, so that the longest they take to find an instrument that was swapped
# onto it does not grow.
FOUND_CHECK_S = 20.0


def held_ports() -> set:
    """A snapshot of every physical port currently held open (any driver)."""
    with SERIAL_LOCK:
        return set(PORTS_IN_USE)


# -- claims ---------------------------------------------------------------------------
def try_claim(port: str) -> bool:
    """Claim ``port`` if no one has: True when this call claimed it."""
    with SERIAL_LOCK:
        if port in PORTS_IN_USE:
            return False
        PORTS_IN_USE.add(port)
        return True


def claim(port: str, timeout: float, *,
          should_stop: Optional[Callable[[], bool]] = None) -> bool:
    """Claim ``port`` for a device, waiting up to ``timeout`` seconds while someone else
    holds it (polled every ``CLAIM_POLL_S``); no new probe starts there meanwhile. False
    when it stayed claimed, or when ``should_stop()`` turned true while waiting. A sure
    find on the port ends here: the device's own answer counts now."""
    deadline = time.monotonic() + max(0.0, timeout)
    with connect_wanted(port):
        while True:
            if try_claim(port):
                with SERIAL_LOCK:
                    _found.pop(port, None)
                return True
            if should_stop is not None and should_stop():
                return False
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(CLAIM_POLL_S, left))


_wanted: "dict[str, int]" = {}          # port -> how many connects want it (SERIAL_LOCK)


@contextlib.contextmanager
def connect_wanted(port: str) -> Iterator[None]:
    """While the block runs somebody wants to connect to ``port``: no new probe starts
    there. A block, so that it ends with the connect, however that ends. Any text will do
    ("" for a device without a port)."""
    with SERIAL_LOCK:
        _wanted[port] = _wanted.get(port, 0) + 1
    try:
        yield
    finally:
        with SERIAL_LOCK:
            _wanted[port] -= 1
            if not _wanted[port]:
                del _wanted[port]


def release(port: str) -> None:
    """Free ``port`` (a no-op when it is not claimed)."""
    with SERIAL_LOCK:
        PORTS_IN_USE.discard(port)


def is_claimed(port: str) -> bool:
    with SERIAL_LOCK:
        return port in PORTS_IN_USE


def _settle() -> None:
    if CLOSE_SETTLE_S > 0:
        time.sleep(CLOSE_SETTLE_S)


class PortClaim:
    """A device's claim on its port, for the length of a connection.

    ``acquire()`` in ``_connect`` before the port is opened (waits for a probe in flight,
    ``PortBusy`` when the port stays claimed); ``release()`` after the port is closed, in
    ``_disconnect`` and on a failed connect. Both are no-ops when there is nothing to do:
    acquire while this claim holds the port (a reconnect without a disconnect), release
    when it does not (the disconnect of a device whose connect failed), so a device never
    frees a claim that someone else took. Thread-safe."""

    def __init__(self, port: str):
        self.port = port
        self._held = False

    @property
    def held(self) -> bool:
        with SERIAL_LOCK:
            return self._held and self.port in PORTS_IN_USE

    def acquire(self, timeout: Optional[float] = None, *,
                should_stop: Optional[Callable[[], bool]] = None) -> None:
        """Claim the port before opening it, waiting up to ``timeout`` seconds
        (``CONNECT_CLAIM_WAIT_S`` when None) while a probe or another device holds it;
        ``PortBusy`` when it stays claimed, or ``should_stop()`` ends the wait."""
        with SERIAL_LOCK:
            if self._held and self.port in PORTS_IN_USE:
                return
            self._held = False
        wait = CONNECT_CLAIM_WAIT_S if timeout is None else timeout
        if not claim(self.port, wait, should_stop=should_stop):
            raise PortBusy(self.port, "claimed by a discovery probe or another device")
        with SERIAL_LOCK:
            self._held = True

    def release(self, *, settle: bool = True) -> None:
        """Release the port if this claim holds it, after ``CLOSE_SETTLE_S`` (``settle``)
        so the next open does not land on a handle still being torn down."""
        with SERIAL_LOCK:
            if not self._held:
                return
        if settle:
            _settle()
        with SERIAL_LOCK:
            if self._held:
                self._held = False
                PORTS_IN_USE.discard(self.port)


# -- probing under a claim --------------------------------------------------------------
_busy_noted: set = set()      # (who, port) a busy probe was logged for at INFO


@dataclass
class _Found:
    """A sure find: the driver, how it finds the instrument again, and when it has to."""
    who: str
    probe: Callable[[str], Any]
    sure: Callable[[Any], bool]
    check_at: float


_found: "dict[str, _Found]" = {}        # port -> the sure find there (under SERIAL_LOCK)


def _left_alone(port: str, who: str) -> bool:
    """True when another driver's sure find on ``port`` keeps ``who`` away; when that find
    is ``FOUND_CHECK_S`` old its own driver looks again first (module docstring)."""
    now = time.monotonic()
    with SERIAL_LOCK:
        found = _found.get(port)
        if found is None or found.who == who:
            return False
        if now < found.check_at:
            return True
        found.check_at = now + FOUND_CHECK_S    # also when the port turns out to be busy
    probe_claimed(port, found.probe, who=found.who, sure=found.sure)
    with SERIAL_LOCK:
        return port in _found


def _note_find(port: str, who: str, probe, sure, result) -> None:
    """Remember the sure find of ``who``, or end the one it does not find any more."""
    with SERIAL_LOCK:
        if sure(result):
            _found[port] = _Found(who, probe, sure, time.monotonic() + FOUND_CHECK_S)
        elif port in _found and _found[port].who == who:
            del _found[port]
            log.info("discovery: %s no longer answers as %s; the other drivers look again",
                     port, who)


def probe_claimed(port: str, probe: Callable[[str], T], *, who: str = "",
                  sure: Optional[Callable[[T], bool]] = None) -> "tuple[bool, Optional[T]]":
    """Run ``probe(port)`` under a claim on ``port`` (the probe contract above).

    Returns ``(True, result)`` when the probe ran. Returns ``(False, None)`` when it
    did not get to a verdict: the port was claimed (a device connected or is
    connecting, another driver is probing it), somebody wants to connect to it, another
    driver has found its instrument there for sure, or the probe raised an exception that
    ``port_busy`` recognises (another program holds the port, or Windows has not freed
    a handle yet). The caller then caches nothing and leaves the port for the next
    pass. Any other exception propagates. The claim is released in a finally, after
    ``CLOSE_SETTLE_S`` when the probe may have opened the port.

    ``sure(result)`` says whether the result is evidence no other instrument gives: the
    other drivers then leave the port alone. Without ``sure`` the driver has no part in
    that, neither its finds nor its looks ("A found port is left alone" above)."""
    if sure is not None and _left_alone(port, who):
        return False, None
    with SERIAL_LOCK:                           # one step: no connect gets in between
        if port in _wanted or not try_claim(port):
            return False, None
    settle = True
    try:
        result = probe(port)
        if sure is not None:
            _note_find(port, who, probe, sure, result)
    except Exception as exc:
        if not port_busy(exc):
            raise
        settle = False                    # it never got the port: nothing to settle
        key = (who, port)
        with SERIAL_LOCK:
            first = key not in _busy_noted
            _busy_noted.add(key)
        log.log(logging.INFO if first else logging.DEBUG,
                "discovery: %s busy for %s (%s); not cached, probed again next pass",
                port, who or "a probe", exc)
        return False, None
    finally:
        if settle:
            _settle()
        release(port)
    with SERIAL_LOCK:
        _busy_noted.discard((who, port))
    return True, result


# -- one serial-port enumeration per discovery pass ---------------------------------
#
# Every serial driver's discover() needs the list of ports. On Windows pyserial's
# comports() walks SetupAPI and costs 0.1–1 s per call; six serial drivers calling it
# every 2 s discovery pass added up to a steady drag (roadmap v1 item 6). The
# discovery worker wraps each pass in port_scan(); inside it, discovery_ports() hands
# every driver the same snapshot. Outside a pass (a driver's discover() called on its
# own, the tests) it enumerates afresh, so nothing else changes.
_scan_ports: "list | None" = None       # the pass's snapshot; set/cleared by the worker


def _is_bluetooth(port) -> bool:
    """A Bluetooth serial port (Windows BTHENUM, or 'Bluetooth' in its texts): no
    instrument lives behind one, and opening one can block for seconds while
    Windows tries to connect — the usual multi-second cost of a Windows scan."""
    text = " ".join(str(getattr(port, a, "") or "")
                    for a in ("hwid", "description", "manufacturer")).upper()
    return "BTHENUM" in text or "BLUETOOTH" in text


_adapters: dict = {}                    # port -> its adapter in the last list (SERIAL_LOCK)


def _enumerate_ports() -> list:
    try:
        import serial.tools.list_ports as list_ports
    except ImportError:
        return []
    ports = [p for p in list_ports.comports() if not _is_bluetooth(p)]
    now = {p.device: tuple(getattr(p, a, None) for a in ("hwid", "serial_number", "location"))
           for p in ports}
    with SERIAL_LOCK:                   # a sure find ends with its port, or its adapter
        for port in [p for p in _found if now.get(p) != _adapters.get(p)]:
            del _found[port]
        _adapters.clear()
        _adapters.update(now)
    return ports


@contextlib.contextmanager
def port_scan():
    """Enumerate the serial ports ONCE for the discovery pass run inside the block
    (every discovery_ports() call in it returns that snapshot)."""
    global _scan_ports
    _scan_ports = _enumerate_ports()
    try:
        yield _scan_ports
    finally:
        _scan_ports = None


def discovery_ports() -> list:
    """The serial ports a driver's discover() should consider (pyserial port infos:
    .device, .serial_number, .location, .hwid): the pass's snapshot inside
    port_scan(), a fresh enumeration outside it. Bluetooth ports are left out."""
    if _scan_ports is not None:
        return list(_scan_ports)
    return _enumerate_ports()
