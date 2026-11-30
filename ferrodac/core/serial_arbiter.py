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
"""

from __future__ import annotations

import contextlib
import threading

# One re-entrant lock + one set shared by ALL serial drivers. RLock so a driver
# that already holds it (discovery) can call a helper that re-acquires it.
SERIAL_LOCK = threading.RLock()
PORTS_IN_USE: set = set()


def held_ports() -> set:
    """A snapshot of every physical port currently held open (any driver)."""
    with SERIAL_LOCK:
        return set(PORTS_IN_USE)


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


def _enumerate_ports() -> list:
    try:
        import serial.tools.list_ports as list_ports
    except ImportError:
        return []
    return [p for p in list_ports.comports() if not _is_bluetooth(p)]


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
