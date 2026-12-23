"""No test process touches a real serial instrument port, child processes included.

Python imports ``sitecustomize`` at every start, so a child started with this folder on
PYTHONPATH (tests/conftest.py, ``_no_real_serial_ports``, puts it there for every test)
sees no serial port and cannot open one. The fixture alone patches only the test's own
process: tests/test_clean_exit.py runs the real app in a child, whose device discovery
sent its probes to the instruments plugged into the machine and changed the speed of a
port another program was reading (2026-12-23, a thermometer on the dev box; the same
harm as on 2026-12-16, which the fixture was written for).
"""

import re

_REAL_PORT = re.compile(r"^(/dev/tty(USB|ACM|S|AMA|XRUSB)\d+|/dev/serial/|/dev/cu\.|COM\d+$)",
                        re.IGNORECASE)


def _install() -> None:
    try:
        import serial
        import serial.tools.list_ports as list_ports
    except ImportError:                          # no pyserial: nothing to guard
        return
    real_open = serial.Serial.open

    def guarded_open(self, *a, **k):
        port = str(getattr(self, "port", "") or "")
        if _REAL_PORT.match(port):
            raise serial.SerialException(
                f"tests never open a real instrument port ({port}); use a pty, "
                "loop:// or a fake")
        return real_open(self, *a, **k)

    list_ports.comports = lambda *a, **k: []
    serial.Serial.open = guarded_open


_install()
