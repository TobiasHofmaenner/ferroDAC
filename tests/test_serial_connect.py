"""The shared serial open+identify handshake helper (ferrodac.core.serial_connect, issue #9).

Unit-tested against a tiny duck-typed `conn` (no pyserial, no driver) that records its op
order, so the warm-up + retry contract is pinned independently of LSA31/LSC."""

import errno

import pytest
import serial

from ferrodac.core import serial_connect
from ferrodac.core.serial_connect import (TERM, PortBusy, open_and_identify, port_busy,
                                          posix_exclusive_kwargs)


class _Ser:
    def __init__(self):
        self.ops = []

    def write(self, d):
        self.ops.append(("write", bytes(d)))

    def flush(self):
        self.ops.append(("flush",))

    def reset_input_buffer(self):
        self.ops.append(("reset",))


class _Conn:
    """A minimal LSA31/LSC-shaped controller: open()/idn()/close()/_ser."""

    def __init__(self, idn_seq, open_raises=None):
        self._idn_seq = list(idn_seq)         # per-idn() call: a raw reply string OR an Exception
        self._ser = None
        self._ser_obj = _Ser()
        self.open_raises = open_raises
        self.closed = False

    def open(self):
        if self.open_raises is not None:
            raise self.open_raises
        self._ser = self._ser_obj
        self._ser.ops.append(("open",))
        return self

    def idn(self):
        self._ser.ops.append(("idn",))
        r = self._idn_seq.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        self.closed = True


def _validate(raw):                           # a stand-in for the driver's _parse_idn
    return ("SN", "FW") if raw == "OK" else None


@pytest.fixture(autouse=True)
def _nosleep(monkeypatch):
    monkeypatch.setattr(serial_connect.time, "sleep", lambda s: None)


def test_warmup_flushes_parser_then_identifies():
    c = _Conn(["OK"])
    assert open_and_identify(c, _validate) == ("SN", "FW")
    ops = [o[0] for o in c._ser_obj.ops]
    assert ops[0] == "open"
    assert ("write", TERM) in c._ser_obj.ops          # a lone terminator flushed the parser…
    i_write = next(i for i, o in enumerate(c._ser_obj.ops) if o == ("write", TERM))
    i_idn = ops.index("idn")
    assert i_write < i_idn                             # …before the first *IDN?
    assert "reset" in ops[i_write:i_idn]              # and the host buffer was reset before it


def test_first_idn_junk_then_clean_on_retry():
    c = _Conn([Exception('ERR,1,"unknown command"'), "OK"])   # 1st sacrificial, 2nd clean
    assert open_and_identify(c, _validate) == ("SN", "FW")
    assert [o for o in c._ser_obj.ops].count(("idn",)) == 2


def test_all_attempts_fail_returns_none_and_caller_owns_close():
    c = _Conn([Exception("e"), Exception("e"), Exception("e")])
    assert open_and_identify(c, _validate, attempts=3) is None
    assert c.closed is False                           # helper never closes — the caller does
    assert [o for o in c._ser_obj.ops].count(("idn",)) == 3


def test_a_clean_but_wrong_device_line_also_retries_then_none():
    c = _Conn(["Keithley,2000", "Keithley,2000", "Keithley,2000"])   # valid line, wrong vendor
    assert open_and_identify(c, _validate, attempts=3) is None


def test_open_failure_propagates_never_masked_as_none():
    c = _Conn(["OK"], open_raises=OSError("port busy"))
    with pytest.raises(OSError):                        # a busy/absent port is NOT a wrong-device None
        open_and_identify(c, _validate)


def test_success_first_attempt_has_no_extra_round_trips():
    c = _Conn(["OK"])
    assert open_and_identify(c, _validate) == ("SN", "FW")
    assert [o for o in c._ser_obj.ops].count(("idn",)) == 1


def test_posix_exclusive_kwargs_platform_gated(monkeypatch):
    monkeypatch.setattr(serial_connect.sys, "platform", "linux")
    assert posix_exclusive_kwargs() == {"exclusive": True}
    monkeypatch.setattr(serial_connect.sys, "platform", "win32")
    assert posix_exclusive_kwargs() == {}


# -- port_busy: "someone holds the port" vs "no such port" / anything else ----------- #

def _win(winerr) -> serial.SerialException:
    """What pyserial's serialwin32 raises when CreateFile fails: the WinError's repr in
    the text, errno None."""
    return serial.SerialException(f"could not open port 'COM3': {winerr!r}")


def _posix(code, text) -> serial.SerialException:
    """What pyserial's serialposix raises when os.open fails: errno set."""
    return serial.SerialException(code, f"could not open port /dev/ttyUSB0: [Errno {code}] {text}")


def _from(cause, outer):
    try:
        raise outer from cause
    except Exception as exc:  # noqa: BLE001 — returned for the check
        return exc


@pytest.mark.parametrize("exc, busy", [
    # Windows, English: another handle holds the COM port (ERROR_ACCESS_DENIED -> errno 13)
    (_win(PermissionError(13, "Access is denied.", None, 5)), True),
    # Windows, German: the message is translated, the class name is not
    (_win(PermissionError(13, "Zugriff verweigert", None, 5)), True),
    # Windows: the port does not exist (unplugged adapter)
    (_win(FileNotFoundError(2, "The system cannot find the file specified.", None, 2)), False),
    # POSIX: no permission / busy / exclusive lock held by another process
    (_posix(errno.EACCES, "Permission denied: '/dev/ttyUSB0'"), True),
    (_posix(errno.EBUSY, "Device or resource busy: '/dev/ttyUSB0'"), True),
    (serial.SerialException(errno.EWOULDBLOCK, "Could not exclusively lock port "
                            "/dev/ttyUSB0: [Errno 11] Resource temporarily unavailable"), True),
    (serial.SerialException("Could not exclusively lock port /dev/ttyUSB0"), True),
    # POSIX: no such port
    (_posix(errno.ENOENT, "No such file or directory: '/dev/ttyUSB9'"), False),
    (FileNotFoundError(errno.ENOENT, "No such file or directory"), False),
    # plain exceptions
    (PermissionError("access denied"), True),
    (PortBusy("COM3", "claimed by a discovery probe"), True),
    (OSError("COM5 is in use"), True),
    (OSError("could not open port 'COM7'"), False),
    (RuntimeError("not an LSC on this port"), False),
    (TimeoutError("no response"), False),
    # judged by an explicit cause too (an Edwards TransportBusy from a USB EBUSY)
    (_from(OSError(errno.EBUSY, "Resource busy"), OSError("the USB bridge is held")), True),
])
def test_port_busy(exc, busy):
    assert port_busy(exc) is busy


def test_port_busy_error_names_the_port_and_is_an_ebusy_oserror():
    exc = PortBusy("COM3", "claimed by a discovery probe")
    assert isinstance(exc, OSError) and exc.errno == errno.EBUSY and exc.port == "COM3"
    assert str(exc) == "COM3 is in use (claimed by a discovery probe)"
    assert str(PortBusy("COM3")) == "COM3 is in use"
