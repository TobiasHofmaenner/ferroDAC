"""Tests never touch the real serial instrument ports of the machine they run on
(tests/conftest.py `_no_real_serial_ports`): on 2026-12-16 test runs probed a Keithley
6221 and an LSA3.1 on the dev box during a calibration."""

import pytest

serial = pytest.importorskip("serial")


def test_no_real_port_is_listed():
    import serial.tools.list_ports as list_ports
    assert list_ports.comports() == []


@pytest.mark.parametrize("port", ["/dev/ttyUSB0", "/dev/ttyACM0", "/dev/ttyS0", "COM3"])
def test_a_real_instrument_port_is_never_opened(port):
    with pytest.raises(serial.SerialException, match="never open a real instrument port"):
        serial.Serial(port, 9600, timeout=0.1)


def test_a_loop_url_still_works():
    s = serial.serial_for_url("loop://", timeout=0.1)
    try:
        s.write(b"ok")
        assert s.read(2) == b"ok"
    finally:
        s.close()


def test_discovery_sees_no_ports():
    from ferrodac.core import serial_arbiter
    assert serial_arbiter.discovery_ports() == []
