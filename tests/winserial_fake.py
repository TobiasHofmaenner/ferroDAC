"""A ``serial.Serial`` with Windows open semantics, for the serial-claim tests.

On Windows a COM port opens exclusively: a second ``CreateFile`` on it fails, from
another program or from another thread of the SAME process, and pyserial raises
``SerialException("could not open port 'COM3': PermissionError(13, 'Access is
denied.', None, 5)")`` (errno None). ``WinSerialBus.Serial`` does the same over
in-memory ports, so the real driver and manager code can be run against it on any OS
(this is the fake the Windows "access denied" investigation reproduced the races
with). No real port is ever opened.

The line is silent: writes vanish, every read returns nothing. ``gate``, when set to
a cleared ``threading.Event``, holds every read until the test sets it, so a test can
keep a probe or a connect inside the port at a known point. ``on_open(port)`` is
called after each successful open (a hook to act mid-sweep). ``events`` records
``(what, port, thread name)`` in order, what being "open", "close" or "denied".

    bus = WinSerialBus()
    monkeypatch.setattr(serial, "Serial", bus.Serial)

Import with ``from winserial_fake import WinSerialBus`` (pytest puts tests/ on
sys.path).
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

import serial


def access_denied(port: str) -> serial.SerialException:
    """The exception pyserial's serialwin32 raises when another handle holds ``port``."""
    return serial.SerialException(
        f"could not open port {port!r}: {PermissionError(13, 'Access is denied.', None, 5)!r}")


class WinSerialBus:
    def __init__(self):
        self.lock = threading.Lock()
        self.held: dict = {}                     # port -> name of the thread that opened it
        self.events: list = []                   # (what, port, thread name), in order
        self.gate: Optional[threading.Event] = None
        self.on_open: Optional[Callable[[str], None]] = None

    def Serial(self, port=None, baudrate=9600, *args, **kwargs) -> "WinSerial":  # noqa: N802
        who = threading.current_thread().name
        with self.lock:
            if port in self.held:
                self.events.append(("denied", port, who))
                raise access_denied(port)
            self.held[port] = who
            self.events.append(("open", port, who))
        hook = self.on_open
        if hook is not None:
            hook(port)
        return WinSerial(self, port, kwargs.get("timeout"))

    def _closed(self, port: str) -> None:
        with self.lock:
            self.held.pop(port, None)
            self.events.append(("close", port, threading.current_thread().name))

    def of(self, what: str, port: Optional[str] = None) -> list:
        """The (port, thread) of every ``what`` event (for ``port`` only, if given)."""
        with self.lock:
            return [(p, t) for w, p, t in self.events
                    if w == what and (port is None or p == port)]

    def first(self, what: str, port: str, thread: str) -> int:
        """Position of the first such event in ``events`` (ValueError if none)."""
        with self.lock:
            return self.events.index((what, port, thread))

    def last(self, what: str, port: str, thread: str) -> int:
        """Position of the last such event in ``events`` (ValueError if none)."""
        with self.lock:
            n = len(self.events)
            return n - 1 - self.events[::-1].index((what, port, thread))


class WinSerial:
    """The slice of ``serial.Serial`` the serial drivers touch, on a silent line."""

    def __init__(self, bus: WinSerialBus, port: str, timeout):
        self._bus = bus
        self.port = port
        self.timeout = timeout
        self.is_open = True

    def _wait(self) -> None:
        gate = self._bus.gate
        if gate is not None:
            gate.wait(10)

    def write(self, data) -> int:
        return len(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass

    def reset_output_buffer(self) -> None:
        pass

    @property
    def in_waiting(self) -> int:
        return 0

    def read(self, n: int = 1) -> bytes:
        self._wait()
        return b""

    def read_until(self, expected=b"\n", size=None) -> bytes:
        self._wait()
        return b""

    def close(self) -> None:
        if self.is_open:
            self.is_open = False
            self._bus._closed(self.port)
