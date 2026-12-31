"""Modbus RTU temperature module driver against an in-memory module.

Framing (CRC-16, the 0x03 request, signed registers), probing, the device
descriptor and identity, the read path (scale / offset / register / slave options,
retries, a Modbus exception as a status-2 reading, link drop and the supervisor's
reconnect) and discovery. The module is ``FakeModbusSerial`` (tests/modbus_fake.py);
the driver's sleeps advance a fake clock instantly.
"""

import math
from types import SimpleNamespace

import pytest

from faults import fake_clock
from modbus_fake import ChattySerial, FakeModbusSerial, FakePort, MuteSerial
from port_looks import others_kept_away
from winserial_fake import access_denied

import ferrodac.devices.modbus_temp as mod
from ferrodac.core import serial_arbiter
from ferrodac.core.device import Status
from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK, is_claimed, try_claim
from ferrodac.devices.modbus_temp import (
    REG_CALIBRATED,
    REG_RAW,
    ModbusTempDevice,
    ModuleInfo,
    crc16,
    hardware_ident,
    read_holding_request,
    to_int16,
)

PORT = "COM9"


@pytest.fixture
def clock(monkeypatch):
    """The driver's clock, frozen; its time.sleep advances it instantly."""
    clk = fake_clock(monkeypatch, mod)
    monkeypatch.setattr(mod.time, "sleep", clk.advance)
    return clk


@pytest.fixture
def module(monkeypatch, clock):
    """A module reading 23.5 °C raw / 23.1 °C calibrated behind a patched
    _open_serial. Devices built with _device() are disconnected at teardown so the
    shared port registry is left clean."""
    fake = FakeModbusSerial({REG_RAW: 235, REG_CALIBRATED: 231})
    port = FakePort(fake)
    monkeypatch.setattr(mod, "_open_serial", port)
    monkeypatch.setattr(ModbusTempDevice, "_cache", {})
    env = SimpleNamespace(fake=fake, port=port, clock=clock, devices=[])
    yield env
    for dev in env.devices:
        dev.disconnect()


def _device(env, connect=True) -> ModbusTempDevice:
    info = mod.probe_port(PORT)
    assert info is not None
    dev = ModbusTempDevice(info)
    env.devices.append(dev)
    if connect:
        dev.connect()
    return dev


def _read(dev):
    return dev._read(dev._sources[0])


def _ports(monkeypatch, *entries):
    """Patch pyserial's port enumeration: entries are (device, serial, location)."""
    rows = [SimpleNamespace(device=d, serial_number=s, location=loc) for d, s, loc in entries]
    monkeypatch.setattr(mod.serial.tools.list_ports, "comports", lambda: list(rows))


# -- framing ----------------------------------------------------------------------- #

def test_crc16_matches_the_reference_vector():
    # the canonical "read one holding register from slave 1" request
    assert crc16(bytes.fromhex("010300000001")) == 0x0A84
    assert read_holding_request(1, 0x0000, 1) == bytes.fromhex("010300000001840A")
    assert read_holding_request(1, 0x000A, 1) == bytes.fromhex("0103000A0001A408")


@pytest.mark.parametrize("raw, value", [
    (0x0000, 0), (0x00EB, 235), (0x7FFF, 32767),
    (0xFFFF, -1), (0xFF38, -200), (0x8000, -32768),
])
def test_to_int16_is_twos_complement(raw, value):
    assert to_int16(raw) == value


# -- probing ----------------------------------------------------------------------- #

def test_probe_port_identifies_a_module_and_closes_the_port(module):
    info = mod.probe_port(PORT)
    assert (info.port, info.baud, info.parity, info.slave) == (PORT, 9600, "N", 1)
    assert info.raw == 235
    assert module.fake.requests == [read_holding_request(1, REG_RAW, 1)]
    assert module.fake.is_open is False                  # probe never holds the port
    assert module.port.opens == [(PORT, 9600, "N")]


def test_probe_port_retries_once_after_a_lost_first_frame(module):
    module.fake.drop_next(1)                             # the adapter eats the first frame
    assert mod.probe_port(PORT) is not None
    assert len(module.fake.requests) == 2


def test_probe_port_accepts_a_module_that_refuses_the_register(module):
    module.fake.exception_next(2)                        # illegal data address: a slave spoke
    info = mod.probe_port(PORT)
    assert info is not None and info.raw == 0


def test_probe_port_rejects_silence_and_foreign_chatter(monkeypatch, clock):
    for other in (MuteSerial(), ChattySerial()):
        monkeypatch.setattr(mod, "_open_serial", FakePort(other))
        assert mod.probe_port(PORT) is None
        assert other.is_open is False


def test_probe_port_gives_up_when_the_port_cannot_open(module):
    module.port.fail = True
    assert mod.probe_port(PORT) is None


# -- descriptor + identity -------------------------------------------------------- #

def test_device_describes_one_temperature_source_and_host_side_options(module):
    dev = _device(module, connect=False)
    d = dev.describe()
    assert d.driver == "modbus_temp"
    assert d.interface.kind == "modbus_rtu"
    assert d.interface.params == {"port": PORT, "baud": 9600, "parity": "N", "slave": 1}
    assert [(s.id, s.unit) for s in d.sources] == [("temperature", "°C")]
    assert d.sources[0].uncertainty is not None
    assert d.primary.id == "temperature"
    assert d.sinks == []
    assert {o.key: o.value for o in d.options} == {
        "slave_id": "1", "register": "raw", "scale": "0.1", "offset": "0.0"}
    assert d.hardware_id == f"MODBUS-TEMP:{PORT}"       # no USB serial: the port


def test_hardware_ident_prefers_the_usb_serial_and_names_a_second_interface():
    assert hardware_ident(ModuleInfo(PORT)) == PORT
    assert hardware_ident(ModuleInfo(PORT, serial="A1B2C3")) == "A1B2C3"
    assert hardware_ident(ModuleInfo(PORT, serial="A1B2C3", usb_interface="0")) == "A1B2C3"
    assert hardware_ident(ModuleInfo(PORT, serial="A1B2C3", usb_interface="1")) == "A1B2C3:if1"


def test_connect_claims_the_port_and_disconnect_releases_it(module):
    dev = _device(module)
    with SERIAL_LOCK:
        assert PORT in PORTS_IN_USE
        assert PORT not in ModbusTempDevice._cache
    assert dev.status == Status.CONNECTED
    dev.disconnect()
    with SERIAL_LOCK:
        assert PORT not in PORTS_IN_USE
    assert module.fake.is_open is False


# -- reading ----------------------------------------------------------------------- #

def test_read_scales_the_signed_register(module):
    dev = _device(module)
    assert _read(dev) == (pytest.approx(23.5), 0)
    module.fake.registers[REG_RAW] = 0xFF38              # −200 → −20.0 °C
    assert _read(dev) == (pytest.approx(-20.0), 0)


def test_options_select_slave_register_scale_and_offset(module):
    dev = _device(module)
    module.fake.slave = 2
    assert _read(dev)[1] == 1                            # nobody at slave 1 any more
    dev.connect()                                        # (the drop closed the link)
    dev.set_option("slave_id", "2")
    assert _read(dev) == (pytest.approx(23.5), 0)
    assert module.fake.requests[-1][0] == 2
    assert dev.describe().interface.params["slave"] == 2
    dev.set_option("slave_id", "0x02")                   # hex is fine, "08" is decimal
    dev.set_option("slave_id", "08")
    assert dev._slave == 8
    dev.set_option("slave_id", "2")
    dev.set_option("register", "cal")
    assert _read(dev) == (pytest.approx(23.1), 0)
    assert module.fake.requests[-1] == read_holding_request(2, REG_CALIBRATED, 1)
    dev.set_option("scale", "0.01")
    dev.set_option("offset", "1.5")
    assert _read(dev) == (pytest.approx(2.31 + 1.5), 0)


@pytest.mark.parametrize("key, bad", [
    ("slave_id", "0"), ("slave_id", "248"), ("slave_id", "one"),
    ("scale", "fast"), ("scale", "nan"), ("offset", ""),
])
def test_bad_option_text_is_refused_and_the_old_value_kept(module, key, bad):
    dev = _device(module)
    before = {o.key: o.value for o in dev.describe().options}
    with pytest.raises(ValueError):
        dev.set_option(key, bad)
    assert {o.key: o.value for o in dev.describe().options} == before
    assert _read(dev) == (pytest.approx(23.5), 0)        # still reading as before


def test_unknown_register_choice_is_ignored(module):
    dev = _device(module)
    dev.set_option("register", "0x0010")
    assert dev.describe().options[1].value == "raw"
    assert dev._register == REG_RAW


def test_read_retries_a_dropped_a_mangled_and_a_cut_reply(module):
    dev = _device(module)
    module.fake.drop_next(1)
    assert _read(dev) == (pytest.approx(23.5), 0)
    module.fake.corrupt_crc_next()
    assert _read(dev) == (pytest.approx(23.5), 0)
    module.fake.truncate_next(4)                         # address, function, count, 1 byte
    assert _read(dev) == (pytest.approx(23.5), 0)
    assert dev._link is not None and dev.describe().last_error is None


def test_a_reply_from_another_slave_never_parses_as_a_value(module):
    dev = _device(module)
    module.fake.answer_as(7)
    module.fake.registers[REG_RAW] = 999                 # what the retry then reads
    assert _read(dev) == (pytest.approx(99.9), 0)
    assert len(module.fake.requests) == 3                # probe, rejected reply, retry


def test_modbus_exception_is_a_status_2_reading_that_keeps_the_link(module):
    dev = _device(module)
    module.fake.exception_next(2)
    value, status = _read(dev)
    assert math.isnan(value) and status == 2
    assert dev._link is not None
    assert "illegal data address" in dev.describe().last_error
    assert dev._link_healthy() is True                   # the module answered: no reconnect
    assert _read(dev) == (pytest.approx(23.5), 0)
    assert dev.describe().last_error is None


def test_three_silent_attempts_drop_the_link_and_the_supervisor_reopens_it(module, monkeypatch):
    dev = _device(module)
    _ports(monkeypatch, (PORT, "", None))
    module.fake.drop_next(3)
    value, status = _read(dev)
    assert math.isnan(value) and status == 1
    assert dev._link is None and dev._link_healthy() is False
    assert "no response" in dev.describe().last_error
    with SERIAL_LOCK:
        assert PORT in PORTS_IN_USE                      # still ours until the supervisor acts
    dev._supervise()                                     # notices the dead link: ERROR + release
    assert dev.status == Status.ERROR
    with SERIAL_LOCK:
        assert PORT not in PORTS_IN_USE
    dev._supervise()                                     # reconnect phase (port present)
    assert dev.status == Status.CONNECTED and dev._link is not None
    assert _read(dev) == (pytest.approx(23.5), 0)
    assert dev.describe().last_error is None


def test_supervisor_waits_while_the_port_is_gone(module, monkeypatch):
    dev = _device(module)
    _ports(monkeypatch)                                  # the adapter was unplugged
    module.fake.fail_writes(OSError("device reports readiness to read but returned no data"))
    assert _read(dev)[1] == 1
    dev._supervise()
    assert dev.status == Status.ERROR
    dev._supervise()
    assert dev.status == Status.ERROR and dev._link is None
    assert dev._port_present() is False
    module.fake.fail_writes(None)
    _ports(monkeypatch, (PORT, "", None))
    assert dev._port_present() is True


# -- discovery --------------------------------------------------------------------- #

def test_discover_probes_each_port_once_skips_held_ports_and_ids_by_usb_serial(
        module, monkeypatch):
    _ports(monkeypatch, ("COM9", "A1B2C3", "1-1.2:1.0"), ("COM10", "A1B2C3", "1-1.2:1.1"),
           ("COM11", "", None))
    with SERIAL_LOCK:
        PORTS_IN_USE.add("COM11")                        # held by another driver
    try:
        found = ModbusTempDevice.discover()
        assert sorted(d._port for d in found) == ["COM10", "COM9"]
        assert sorted(d.describe().hardware_id for d in found) == [
            "MODBUS-TEMP:A1B2C3", "MODBUS-TEMP:A1B2C3:if1"]
        assert sorted(p for p, _, _ in module.port.opens) == ["COM10", "COM9"]
        again = ModbusTempDevice.discover()              # cached verdicts: no new probes
        assert len(again) == 2 and len(module.port.opens) == 2
    finally:
        with SERIAL_LOCK:
            PORTS_IN_USE.discard("COM11")


def test_discover_forgets_a_port_that_went_away(module, monkeypatch):
    _ports(monkeypatch, ("COM9", "", None))
    assert len(ModbusTempDevice.discover()) == 1
    assert not others_kept_away("COM9")                  # any slave may have answered
    _ports(monkeypatch)
    assert ModbusTempDevice.discover() == []
    assert ModbusTempDevice._cache == {}


def test_discover_without_pyserial_is_empty(monkeypatch):
    monkeypatch.setattr(mod, "HAVE_SERIAL", False)
    assert ModbusTempDevice.discover() == []
    assert mod.list_ports() == []


def test_discover_holds_a_port_only_while_probing_and_skips_one_claimed_mid_sweep(
        module, monkeypatch):
    """Each port is claimed for the length of its probe only; a port a device claims
    while the sweep is on another one is left alone (B1) and probed on the next pass
    once it is free again."""
    _ports(monkeypatch, (PORT, "", None), ("COM_LATE", "", None))
    real_probe = mod.probe_port
    seen: list = []
    late: list = []

    def probe(p):
        seen.append((p, is_claimed(p)))
        if not late:                                     # a device starts connecting
            late.append(({PORT, "COM_LATE"} - {p}).pop())
            assert try_claim(late[0])
        return real_probe(p)
    monkeypatch.setattr(mod, "probe_port", probe)
    try:
        assert len(ModbusTempDevice.discover()) == 1
        assert seen == [(seen[0][0], True)]              # claimed while probing, once
        assert not is_claimed(seen[0][0])                # released after
        assert late[0] not in ModbusTempDevice._cache    # never probed, no verdict
    finally:
        serial_arbiter.release(late[0])
    assert len(ModbusTempDevice.discover()) == 2         # free again: probed now
    assert [p for p, _ in seen] == [seen[0][0], late[0]]


def test_a_busy_port_is_not_cached_and_is_found_on_the_next_pass(module, monkeypatch):
    """An open refused with 'Access is denied' is no verdict (B4: it used to cache the
    port as 'not a module' until a restart): the port is probed again next pass."""
    _ports(monkeypatch, (PORT, "", None))
    module.port.fail = access_denied(PORT)
    with pytest.raises(Exception, match="Access is denied"):
        mod.probe_port(PORT)                             # a busy open raises, never None
    assert ModbusTempDevice.discover() == []
    assert PORT not in ModbusTempDevice._cache and not is_claimed(PORT)
    module.port.fail = False
    assert [d.instance_id for d in ModbusTempDevice.discover()] == [f"modbus_temp:{PORT}"]


def test_the_supervisor_reconnect_waits_for_a_probe_holding_the_port(module, monkeypatch):
    """A dropped link releases the port; a discovery probe may claim it before the
    supervisor reconnects. The reconnect then waits for the claim (PortBusy after
    CONNECT_CLAIM_WAIT_S, still ERROR, retried next cycle) instead of opening over it."""
    monkeypatch.setattr(serial_arbiter, "CONNECT_CLAIM_WAIT_S", 0.05)
    dev = _device(module)
    _ports(monkeypatch, (PORT, "", None))
    module.fake.drop_next(3)
    _read(dev)
    dev._supervise()                                     # link down: ERROR + release
    assert dev.status == Status.ERROR and not is_claimed(PORT)
    opens = len(module.port.opens)
    assert try_claim(PORT)                               # a probe takes it
    try:
        dev._supervise()
        assert dev.status == Status.ERROR and "in use" in dev.describe().last_error
        assert len(module.port.opens) == opens           # never opened over the probe
    finally:
        serial_arbiter.release(PORT)
    dev._throttle_at.clear()                             # skip the reconnect backoff
    dev._supervise()
    assert dev.status == Status.CONNECTED and is_claimed(PORT)
