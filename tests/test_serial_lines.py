"""Truncated serial lines are rejected, never parsed as values (audit devices-F8).

pyserial's ``read_until`` returns whatever arrived when its timeout fires, with or
without the terminator, so a line cut mid-transfer looks exactly like a complete one:
'0,1.2345E-0' parses as a 1.2345 mbar reading, '1.000000' as 1 A.
``serial_connect.read_line`` rejects such fragments (``TruncatedLine``) and every
line driver maps that to its own protocol error: the TPG 256 A and QMS 200
(``ProtocolError``; ``DataLost`` for a QMS data line), the Keithley 6221
(``Keithley6221Error``) and the LSA3.1 (``LSA31Error``).

The serial port is ``_ScriptedSerial``: each ``read_until`` pops the next scripted
chunk, which is exactly what one read returned on the wire.

The TPG and QMS hardware ids of the ports of one multi-port USB adapter (AVD-12) are
pinned at the end.
"""

import math
from types import SimpleNamespace

import pytest

import ferrodac.core.serial_connect as sc
import ferrodac.devices.keithley6221 as k6221
import ferrodac.devices.lsa31 as lsa31
import ferrodac.devices.qms200 as qms
import ferrodac.devices.tpg256a as tpg

ACK_LINE = b"\x06\r\n"


class _ScriptedSerial:
    """The pyserial surface the line drivers touch. ``read_until`` pops the next
    scripted chunk (``b""`` once the script is spent: a clean timeout); writes are
    logged in ``writes`` and ``reset_input_buffer`` calls counted in ``resets``."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.writes = []
        self.resets = 0
        self.is_open = True

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def read_until(self, expected=b"\n", size=None):
        return self.chunks.pop(0) if self.chunks else b""

    def reset_input_buffer(self):
        self.resets += 1

    def close(self):
        self.is_open = False


@pytest.fixture
def no_sleep(monkeypatch):
    """Settles and retry back-offs cost no wall time (``time`` is one module, so this
    covers serial_connect and every driver)."""
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)


# -- read_line ------------------------------------------------------------------ #

def test_read_line_terminated():
    ser = _ScriptedSerial([b"0,1.2345E-06\r\n", b"1.0\n", b"2.0\r"])
    assert sc.read_line(ser, b"\n", settle=0) == b"0,1.2345E-06\r\n"
    # an alternative terminator listed in `also` ends a line too
    assert sc.read_line(ser, b"\r", also=(b"\n",), settle=0) == b"1.0\n"
    assert sc.read_line(ser, b"\r", also=(b"\n",), settle=0) == b"2.0\r"
    assert ser.resets == 0


def test_read_line_clean_timeout_returns_empty():
    ser = _ScriptedSerial([])
    assert sc.read_line(ser, b"\n", settle=0) == b""   # nothing arrived: not a fragment
    assert ser.resets == 0


def test_read_line_fragment_raises_and_resets():
    ser = _ScriptedSerial([b"0,1.2345E-0"])
    with pytest.raises(sc.TruncatedLine) as ei:
        sc.read_line(ser, b"\n", settle=0)
    assert ei.value.fragment == b"0,1.2345E-0"
    assert ser.resets == 1                              # the late tail is dropped


# -- TPG 256 A -------------------------------------------------------------------- #

def test_tpg_truncated_pressure_is_retried(no_sleep):
    ser = _ScriptedSerial([ACK_LINE, b"0,1.2345E-0", ACK_LINE, b"0,1.2345E-06\r\n"])
    link = tpg._Link(ser, "COM_TEST", 9600)
    assert link.read_pressure(1) == (0, 1.2345e-06)      # not (0, 1.2345)
    assert ser.writes.count(b"PR1\r\n") == 2


def test_tpg_persistent_truncation_raises(no_sleep):
    ser = _ScriptedSerial([ACK_LINE, b"0,1.2345E-0"] * 3)
    link = tpg._Link(ser, "COM_TEST", 9600)
    with pytest.raises(tpg.ProtocolError, match="PR1 failed after 3"):
        link.read_pressure(1)


# -- QMS 200 ------------------------------------------------------------------------ #

def test_qms_truncated_mdb_rejected(no_sleep):
    ser = _ScriptedSerial([ACK_LINE, b"+1.00300E-1"])   # cut from '+1.00300E-11'
    link = qms._Link(ser, "COM_TEST", 19200)
    with pytest.raises(qms.DataLost):
        link.query("MDB", flush=False, attempts=1)
    assert ser.writes == [b"MDB\r", qms.ENQ]             # asked once, never re-asked


class _FakeLink:
    """A qms200 ``_Link`` stand-in answering ``query`` from a script of
    ``(mnemonic, reply)`` steps; a reply that is an exception instance is raised."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.resyncs = 0

    def query(self, mnemonic, attempts=3, flush=True):
        self.calls.append((mnemonic, attempts, flush))
        want, reply = self.script.pop(0)
        assert mnemonic == want
        if isinstance(reply, Exception):
            raise reply
        return reply

    def resync(self):
        self.resyncs += 1


def test_qms_drain_counts_lost_point(no_sleep):
    dev = qms.QMS200Device(qms.ProbeResult("COM_TEST", 19200, 0))
    dev._streaming = True
    dev._link = _FakeLink([
        ("MBH", "0,0,0,3"),
        ("MDB", "+1.00300E-11"),
        ("MDB", qms.DataLost("truncated data line b'+1.00300E-1'")),
        ("MDB", "+2.00000E-11"),
        ("MBH", "1,0,0,0"),
    ])
    points, complete = dev._drain_scan()
    assert points == [1.003e-11, 2e-11] and complete is True
    assert dev._last_sweep_lost == 1
    assert [c for c in dev._link.calls if c[0] == "MDB"] == [("MDB", 1, False)] * 3
    assert dev._link.resyncs == 0                       # a lost point is not a desync


# -- Keithley 6221 -------------------------------------------------------------------- #

def test_keithley_truncated_current_is_not_a_value(no_sleep):
    k = k6221.Keithley6221("COM_TEST")
    k._ser = _ScriptedSerial([b"1.000000"])             # SOUR:CURR? cut before its CR
    with pytest.raises(k6221.Keithley6221Error, match="truncated"):
        k.get_current()

    dev = k6221.Keithley6221Device(k6221.ProbeResult(port="COM_TEST"))
    dev._k = k6221.Keithley6221("COM_TEST")
    dev._k._ser = _ScriptedSerial([b"1\r", b"1.000000"])    # OUTP? fine, SOUR:CURR? cut
    value, status = dev._read(dev._sources[0])
    assert math.isnan(value) and status == 1


def test_keithley_lf_only_terminator_still_accepted(no_sleep):
    k = k6221.Keithley6221("COM_TEST")
    k._ser = _ScriptedSerial([b"1.000000E-06\n"])      # an instrument set to LF-only
    assert k.get_current() == 1e-06


# -- LSA3.1 ------------------------------------------------------------------------------- #

def test_lsa31_truncated_meas_raises(no_sleep):
    lsa = lsa31.LSA31("COM_TEST")
    # MEAS? cut inside its status field: '0x0' of '0x08' would parse as status 0
    lsa._ser = _ScriptedSerial([b"8.90000e-08,nan,5.00200e+03,2.28000e+01,7.91000e+00,0x0"])
    with pytest.raises(lsa31.LSA31Error, match="truncated"):
        lsa.meas()


# -- one multi-port USB adapter, one instrument per port (AVD-12) ------------------------ #
# On Linux every port of an FT2232/FT4232 reports the ADAPTER's USB serial; only the
# interface number in the port's location tells them apart. Interface 0 (and a port
# whose location has none) keeps the id the drivers built before.

_ADAPTER_PORTS = [
    SimpleNamespace(device="/dev/ttyUSB0", serial_number="FT4XYZ", location="1-1.2:1.0"),
    SimpleNamespace(device="/dev/ttyUSB1", serial_number="FT4XYZ", location="1-1.2:1.1"),
    SimpleNamespace(device="COM7", serial_number="FT4XYZ", location="1-1.3:x.3"),   # Windows
    SimpleNamespace(device="/dev/ttyUSB5", serial_number="", location="1-1.4:1.1"),
    SimpleNamespace(device="/dev/ttyS0", serial_number=None, location=None),
]


def _discover_on_adapter(monkeypatch, mod, cls, probe):
    monkeypatch.setattr(mod, "HAVE_SERIAL", True)
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports",
                        lambda: list(_ADAPTER_PORTS))
    monkeypatch.setattr(mod, "probe_port", probe)
    monkeypatch.setattr(cls, "_cache", {})            # every port probed afresh
    return {d.instance_id: d.describe().hardware_id for d in cls.discover()}


def test_tpg_hardware_id_includes_nonzero_interface(monkeypatch):
    ids = _discover_on_adapter(monkeypatch, tpg, tpg.TPG256ADevice,
                               lambda port: tpg.ProbeResult(port, 9600, []))
    assert ids == {
        "tpg:/dev/ttyUSB0": "TPG256A:FT4XYZ",          # interface 0: unchanged
        "tpg:/dev/ttyUSB1": "TPG256A:FT4XYZ:if1",
        "tpg:COM7": "TPG256A:FT4XYZ:if3",
        "tpg:/dev/ttyUSB5": "TPG256A:/dev/ttyUSB5",    # no serial: the port, as before
        "tpg:/dev/ttyS0": "TPG256A:/dev/ttyS0",
    }


def test_qms_hardware_id_includes_nonzero_interface(monkeypatch):
    ids = _discover_on_adapter(monkeypatch, qms, qms.QMS200Device,
                               lambda port: qms.ProbeResult(port, 19200, 0))
    assert ids == {
        "qms:/dev/ttyUSB0": "QMS200:FT4XYZ",
        "qms:/dev/ttyUSB1": "QMS200:FT4XYZ:if1",
        "qms:COM7": "QMS200:FT4XYZ:if3",
        "qms:/dev/ttyUSB5": "QMS200:/dev/ttyUSB5",
        "qms:/dev/ttyS0": "QMS200:/dev/ttyS0",
    }
