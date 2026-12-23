"""A device id saved with only a port name is never taken over (DESIGN §6.1).

A session or layout names each device by (uuid, driver, hardware id). Where an
instrument has no serial number to go by, the hardware id is the port it was plugged
into ("TPG256A:COM3"): on another bench a DIFFERENT instrument answers at COM3. Up to
1.4.5 opening bench A's layout there gave that instrument A's uuid, and both benches
recorded under the same keys on the hub.

Bench A and bench B are two registries; the instruments are real driver objects built
from what a probe returns, with the serial I/O stubbed out (no port is ever opened).
"""
import json
import logging
import os
import time

import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Source
from ferrodac.core.identity import (DeviceRegistry, Fingerprint, names_only_a_port,
                                    usb_serial_is_own)
from ferrodac.core.manager import DeviceManager
from ferrodac.devices import (camera, edwards_next, extech_sdl200, inficon_bpg400,
                              keithley6221, lsa31, lsc, modbus_temp, qms200, tpg256a)

# what pyserial calls a port on Windows, Linux and macOS
PORTS = ["COM3", "COM12", "/dev/ttyUSB0", "/dev/ttyACM1", "/dev/cu.usbserial-1410",
         "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"]
SCHEMA = {"sources": [], "sinks": []}


def _tpg(port, serial="", **kw):
    return tpg256a.TPG256ADevice(tpg256a.ProbeResult(
        port, 9600, [tpg256a.GaugeInfo(1, "PKR", True, "PKR")], serial=serial, **kw))


def _qms(port, serial="", **kw):
    return qms200.QMS200Device(qms200.ProbeResult(port, 19200, 0, serial=serial, **kw))


def _modbus(port, serial="", **kw):
    return modbus_temp.ModbusTempDevice(modbus_temp.ModuleInfo(port, serial=serial, **kw))


def _bpg(port, serial="", **kw):
    return inficon_bpg400.BPG400Device(inficon_bpg400.GaugeInfo(
        port, next(iter(inficon_bpg400.SENSOR_TYPES)), "1.0", "mbar", usb_serial=serial,
        **kw))


def _sdl200(port, serial="", **kw):
    return extech_sdl200.SDL200Device(extech_sdl200.MeterInfo(port, usb_serial=serial, **kw))


def _keithley(port, serial="", idn=""):
    return keithley6221.Keithley6221Device(
        keithley6221.ProbeResult(port, serial=idn, usb_serial=serial))


def _lsa(port, serial=""):
    return lsa31.LSA31Device(lsa31.ProbeResult(port, serial=serial))


def _lsc(port, serial=""):
    return lsc.LSCDevice(lsc.ProbeResult(port, serial=serial, schema=SCHEMA))


def _edwards(port, serial="", kind="serial", drive=""):
    return edwards_next.EdwardsNextDevice(edwards_next.PumpInfo(
        edwards_next.Candidate(kind, port), 1,
        edwards_next.PumpIdentity("nEXT-P1", serial=serial, drive_serial=drive)))


ADAPTER = [_tpg, _qms, _modbus, _bpg, _sdl200, _keithley]       # goes by the USB adapter's serial
OWN_SERIAL = [_lsa, _lsc, _edwards]                    # …by the instrument's own


# -- which hardware ids name only a port ---------------------------------------------

@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize("make", ADAPTER + OWN_SERIAL)
def test_without_a_serial_number_a_device_goes_by_its_port(make, port):
    """What the driver knows from its probe, and what it reads from the id in a saved
    session (the device not here), agree on every platform's port names."""
    dev = make(port)
    assert dev.port_identity
    assert port in dev.fingerprint.hardware_id
    assert type(dev).port_only_id(dev.fingerprint.hardware_id)


@pytest.mark.parametrize("make", ADAPTER + OWN_SERIAL)
def test_a_serial_number_names_the_instrument(make):
    dev = make("COM3", serial="A50285BI")
    assert not dev.port_identity
    assert not type(dev).port_only_id(dev.fingerprint.hardware_id)


@pytest.mark.parametrize("make", [_tpg, _qms, _modbus, _bpg, _sdl200])
def test_a_port_of_a_multi_port_adapter_with_a_serial_is_no_port_name(make):
    dev = make("/dev/ttyUSB1", serial="FT4XYZ", usb_interface="1")
    assert dev.fingerprint.hardware_id.endswith("FT4XYZ:if1")
    assert not dev.port_identity
    assert not type(dev).port_only_id(dev.fingerprint.hardware_id)


@pytest.mark.parametrize("stand_in", ["6&2afb51a5&0&2", "5"])
@pytest.mark.parametrize("make", ADAPTER)
def test_windows_stand_in_for_a_missing_usb_serial_is_a_port(make, stand_in):
    """Windows names a USB device without a serial number after its place on the bus,
    and pyserial reports that (or, for an FTDI adapter, its first field)."""
    assert not usb_serial_is_own(stand_in)
    dev = make("COM3", serial=stand_in)
    assert dev.port_identity
    assert type(dev).port_only_id(dev.fingerprint.hardware_id)


def test_the_probe_knows_a_port_the_text_does_not_show():
    """A virtual port may have any name (com0com: CNCA0). The device was found without
    a serial number, so it goes by its port, whatever that is called."""
    dev = _tpg("CNCA0")
    assert dev.port_identity
    assert not names_only_a_port(dev.fingerprint.hardware_id)


def test_instruments_with_their_own_serial_are_not_judged_by_the_adapter():
    dev = _keithley("COM3", idn="4012345")
    assert dev.fingerprint.hardware_id == "KEITHLEY6221:4012345" and not dev.port_identity
    pump = _edwards("3-3", kind="usb", drive="D123456")        # the controller's serial
    assert pump.fingerprint.hardware_id == "EDWARDS-NEXT:drive-D123456"
    assert not pump.port_identity
    assert not type(pump).port_only_id(pump.fingerprint.hardware_id)


def test_an_edwards_pump_on_raw_usb_without_a_serial_goes_by_the_usb_path():
    pump = _edwards("3-3", kind="usb")
    assert pump.fingerprint.hardware_id == "edwards_next:usb:3-3"
    assert pump.port_identity
    assert type(pump).port_only_id(pump.fingerprint.hardware_id)


GUID = "#{e5323777-f976-4f5b-9b55-b94699c46e44}\\global"


@pytest.mark.parametrize("cam_id, place", [
    ("/dev/video0", True),                                                  # Linux
    ("0x1420000005ac8600", True),                                           # macOS
    (r"\\?\usb#vid_046d&pid_0825&mi_00#7&1a2b3c4d&0&0000" + GUID, True),    # a webcam
    (r"\\?\usb#vid_046d&pid_0825", True),               # the id cut to 24 characters
    (r"\\?\root#camera#0000" + GUID, True),                                 # a virtual one
    (r"\\?\usb#vid_199e&pid_8101#42810345" + GUID, False),   # one with a serial number
])
def test_a_camera_goes_by_its_path_unless_that_holds_its_serial(cam_id, place):
    dev = camera.CameraDevice(None, [], "cam:" + cam_id, "Cam")
    assert dev.port_identity is place
    assert camera.CameraDevice.port_only_id(cam_id) is place


def test_the_port_scoped_form_names_a_port():
    """AVD-12: two devices share one hardware id and the manager tells them apart by
    the port, so on another bench the scoped id does not say which of them it is."""
    dev = _tpg("/dev/ttyUSB1", serial="FT4XYZ")
    assert not dev.port_identity
    dev._fingerprint_override = Fingerprint("tpg256a", "TPG256A:FT4XYZ#tpg:/dev/ttyUSB1")
    assert dev.port_identity
    assert names_only_a_port("TPG256A:FT4XYZ#tpg:/dev/ttyUSB1")
    assert names_only_a_port("TPG256A:FT4XYZ#tpg:COM4")
    assert edwards_next.EdwardsNextDevice.port_only_id(
        "EDWARDS-NEXT:123456#edwards_next:usb:3-3")


def test_other_ids_are_no_port_names():
    """The simulated devices, a Python device and the Shelly account do not go by a
    port: a layout switches them on as before."""
    from ferrodac.devices.fake import FakePowerSupply
    from ferrodac.devices.python_device import PythonDevice
    from ferrodac.devices.shelly_cloud import ShellyCloud
    for dev in (FakePowerSupply.discover()[0], ShellyCloud(), PythonDevice.new()):
        assert not dev.port_identity
        assert not type(dev).port_only_id(dev.fingerprint.hardware_id)


def test_a_driver_that_gives_no_hardware_id_goes_by_an_address():
    class Plain(BaseDevice):
        driver = "takeover_plain"

        @classmethod
        def discover(cls):
            return []

    assert Plain("plain:slot-1", "Plain", Interface("sim"), [Source("a", "A")]).port_identity


# -- bench A's layout on bench B -------------------------------------------------------

def _offline(dev, rate=None):
    """``dev`` with its I/O stubbed: connect succeeds without opening a port."""
    dev._connect = lambda: None
    dev._disconnect = lambda: None
    dev._read = lambda source: (1.0, 0)
    if rate:
        dev.set_rate_hz(rate)
    return dev


def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


@pytest.fixture
def bench(qapp, tmp_path):
    """``bench(name)`` → a DeviceManager over that bench's registry.json (a second
    call: the same bench after a restart), with ``.off``: what devices_left_off
    named, as (name, runs here)."""
    made = []

    def make(name, drivers=()):
        reg = DeviceRegistry(str(tmp_path / name / "registry.json"))
        mgr = DeviceManager(list(drivers), registry=reg)
        mgr.off = []
        mgr.devices_left_off.connect(
            lambda items: mgr.off.extend(item[:2] for item in items))
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        mgr.stop()
    qapp.processEvents()


def _saved_on(mgr, *devs):
    """The devices of a layout saved on bench ``mgr`` while ``devs`` run there."""
    mgr._merge_found(list(devs))
    for d in devs:
        mgr.add(d.instance_id)
    return mgr.export_active()


def _file(mgr):
    with open(mgr.registry.path, encoding="utf-8") as fh:
        return json.load(fh)


@pytest.mark.parametrize("make, port", [
    (_tpg, "COM3"), (_tpg, "/dev/ttyUSB0"), (_modbus, "COM3"), (_qms, "/dev/ttyUSB0"),
    (_bpg, "COM3"), (_keithley, "COM3"), (_edwards, "COM5"), (_lsa, "/dev/ttyACM0"),
    (lambda _p: camera.CameraDevice(None, [], "cam:/dev/video0", "Cam"), "")])
def test_another_benchs_layout_never_names_the_instrument_on_the_same_port(
        qapp, bench, caplog, make, port):
    """The takeover itself: B has another instrument on the port A's was on. Opening
    A's layout leaves it alone; added by the user, it records under B's own uuid."""
    a, b = bench("a"), bench("b")
    layout = _saved_on(a, _offline(make(port)))
    ua = layout[0]["uuid"]
    mine = _offline(make(port))
    b._merge_found([mine])
    with caplog.at_level(logging.WARNING, logger="manager"):
        b.request_devices(layout)
    assert mine.uuid is None and not b.is_active(mine.instance_id)
    assert b._pending == {}                              # nothing waits for A's device
    assert b.registry.resolve(ua) is None
    assert [running for _name, running in b.off] == [False]
    assert len(caplog.records) == 1 and ua in caplog.text    # said once, not per scan
    b._merge_found([mine])
    b.available_changed.emit()
    assert len(caplog.records) == 1 and not b.is_active(mine.instance_id)

    b.add(mine.instance_id, user=True)
    assert mine.uuid and mine.uuid != ua
    assert b.export_active()[0]["uuid"] == mine.uuid


def test_a_layout_opened_before_the_instrument_is_plugged_in(qapp, bench):
    """Nothing on COM3 yet: the driver reads the port off the saved id. An instrument
    plugged in there later is neither switched on nor given A's uuid."""
    a, b = bench("a"), bench("b", [tpg256a.TPG256ADevice])
    layout = _saved_on(a, _offline(_tpg("COM3")))
    b.request_devices(layout)
    assert b._pending == {} and b.off == [("TPG 256 A (COM3)", False)]
    late = _offline(_tpg("COM3"))
    b._merge_found([late])
    qapp.processEvents()
    assert not b.is_active(late.instance_id)
    b.add(late.instance_id)
    assert late.uuid != layout[0]["uuid"]


def test_a_running_instrument_keeps_its_uuid_and_its_settings(qapp, bench):
    """B's own instrument runs on that port already: A's rate, options and saved
    outputs are for A's instrument and do not reach it."""
    a, b = bench("a"), bench("b")
    layout = _saved_on(a, _offline(_tpg("COM3"), rate=4.0))
    layout[0]["sink_values"] = {"sen1": True}
    mine = _offline(_tpg("COM3"), rate=2.0)
    _saved_on(b, mine)
    ub = mine.uuid
    b.request_devices(layout)
    _spin(qapp, lambda: False, timeout=0.1)
    assert mine.uuid == ub and mine._rate_hz == 2.0
    assert b._saved_outputs == {}
    assert b.off == [("TPG 256 A (COM3)", True)]
    assert _file(b)["aliases"] == {}


def test_a_port_scoped_id_is_not_taken_over(qapp, bench):
    """AVD-12: A told its two instruments behind one adapter serial apart by the port.
    On B the one that goes by the adapter's serial is adopted, the port-scoped one is
    not. A itself reopens both as before."""
    a = bench("a")
    layout = _saved_on(a, _offline(_tpg("/dev/ttyUSB0", serial="0001")),
                       _offline(_tpg("/dev/ttyUSB1", serial="0001")))
    assert layout[1]["hardware_id"] == "TPG256A:0001#tpg:/dev/ttyUSB1"
    b = bench("b")
    one = _offline(_tpg("/dev/ttyUSB1", serial="0001"))
    b._merge_found([one])
    b.request_devices(layout[1:])
    assert not b.is_active(one.instance_id) and b.off == [("TPG 256 A (/dev/ttyUSB1)", False)]
    b.request_devices(layout[:1])
    assert _spin(qapp, lambda: one.uuid == layout[0]["uuid"])

    again = bench("a")
    d0 = _offline(_tpg("/dev/ttyUSB0", serial="0001"))
    d1 = _offline(_tpg("/dev/ttyUSB1", serial="0001"))
    again._merge_found([d0, d1])
    again.request_devices(layout)
    assert _spin(qapp, lambda: not again._pending)
    assert [d0.uuid, d1.uuid] == [e["uuid"] for e in layout] and again.off == []


def _twins():
    """Two TPGs behind adapters that both report the factory serial 0001 (AVD-12)."""
    return (_offline(_tpg("/dev/ttyUSB0", serial="0001")),
            _offline(_tpg("/dev/ttyUSB1", serial="0001")))


@pytest.mark.parametrize("found", [(0, 1), (1, 0), (1,)],
                         ids=["both", "second found first", "only the second"])
def test_an_id_the_session_itself_shows_twice_names_neither_instrument(
        qapp, bench, tmp_path, found):
    """The registry is lost, or the data folder moved to a new PC: the port-scoped
    entry is left off, and "TPG256A:0001" alone fits either instrument. Adopted, it
    switched the SECOND one on under the first one's uuid when that was found first or
    was the only one here."""
    session = _saved_on(bench("a"), *_twins())
    path = tmp_path / "a" / "registry.json"
    path.unlink()
    a = bench("a")
    pair = _twins()
    a._merge_found([pair[i] for i in found])
    a.request_devices(session)
    _spin(qapp, lambda: False, timeout=0.1)
    assert [d.uuid for d in pair] == [None, None] and a._pending == {}
    assert a.off == [("TPG 256 A", False), ("TPG 256 A (/dev/ttyUSB1)", False)]
    for i in found:
        a.add(pair[i].instance_id, user=True)
    got = [pair[i].uuid for i in found]
    assert len(set(got)) == len(found) and not set(got) & {e["uuid"] for e in session}


@pytest.mark.parametrize("found", [(0, 1), (1, 0), (1,)],
                         ids=["both", "second found first", "only the second"])
def test_an_older_registry_copy_does_not_mix_up_two_adapters_of_one_serial(
        qapp, bench, tmp_path, found):
    """registry.json is a copy from before the second TPG was added (a backup put back):
    it knows the first one's uuid. The first one comes back as ever; the second is left
    off, never switched on as the first one, and added it gets its own uuid, which it
    keeps after a restart."""
    a = bench("a")
    first, second = _twins()
    _saved_on(a, first)
    path = tmp_path / "a" / "registry.json"
    backup = path.read_bytes()
    session = _saved_on(a, second)
    path.write_bytes(backup)

    a = bench("a")
    pair = _twins()
    a._merge_found([pair[i] for i in found])
    a.request_devices(session)
    _spin(qapp, lambda: False, timeout=0.1)
    assert pair[0].uuid == (session[0]["uuid"] if 0 in found else None)
    assert pair[1].uuid is None and a.off == [("TPG 256 A (/dev/ttyUSB1)", False)]
    a.add(pair[1].instance_id, user=True)
    own = pair[1].uuid
    assert own and own not in {e["uuid"] for e in session}

    saved = a.export_active()
    a = bench("a")
    pair = _twins()
    a._merge_found([pair[1]])                             # the second one alone, first
    a.request_devices(saved)
    assert _spin(qapp, lambda: a.is_active(pair[1].instance_id)) and pair[1].uuid == own


def test_the_known_instrument_on_that_port_is_not_told_apart_from_itself(qapp, bench):
    """The adapters were swapped since: the instrument the registry knows runs on the
    port the session has the other one on. It keeps its uuid, also after a restart."""
    a = bench("a")
    session = _saved_on(a, *_twins())
    b = bench("b")
    b.registry.adopt(session[0]["uuid"], Fingerprint("tpg256a", "TPG256A:0001"))
    known = _twins()[1]
    mine = _saved_on(b, known)
    assert known.uuid == session[0]["uuid"]
    b.request_devices(session)
    assert b.off == [("TPG 256 A (/dev/ttyUSB1)", True)]
    b = bench("b")
    known = _twins()[1]
    b._merge_found([known])
    b.request_devices(mine)
    assert _spin(qapp, lambda: known.uuid == session[0]["uuid"])


def test_a_bench_with_an_adapter_of_that_serial_keeps_its_own_uuid(qapp, bench):
    """B's own TPG reports 0001 too, on the port of A's second one. A's layout neither
    aliases A's uuid to it nor writes anything into B's registry."""
    layout = _saved_on(bench("a"), *_twins())
    b = bench("b")
    mine = _twins()[1]
    _saved_on(b, mine)
    ub, before = mine.uuid, _file(b)
    b.request_devices(layout)
    assert b.off == [("TPG 256 A", True), ("TPG 256 A (/dev/ttyUSB1)", True)]
    assert mine.uuid == ub and _file(b) == before


def test_a_camera_id_cut_to_the_model_is_not_taken_over(qapp, bench):
    """An old layout names a camera by the first 24 characters of its id, i.e. by its
    model. B's camera of that model has a serial number, but it is not A's camera."""
    cid = r"\\?\usb#vid_199e&pid_8101#42810345" + GUID
    b = bench("b", [camera.CameraDevice])
    cam = _offline(camera.CameraDevice(None, [], "cam:" + cid, "Cam"))
    b._merge_found([cam])
    b.request_devices([{"uuid": "u-a", "driver": "camera", "hardware_id": cid[:24],
                        "friendly": "Cam", "options": {}}])
    assert not b.is_active(cam.instance_id) and b.off == [("Cam", False)]
    b.add(cam.instance_id)
    assert cam.uuid != "u-a"


# -- what stays as it was ---------------------------------------------------------------

@pytest.mark.parametrize("here", [True, False], ids=["plugged in", "plugged in later"])
def test_an_instrument_with_a_serial_number_keeps_one_uuid_across_benches(
        qapp, bench, here):
    """A's instrument itself, carried over to B: the layout switches it on under its
    own uuid, also when it is plugged in after B was restarted."""
    a, b = bench("a"), bench("b", [tpg256a.TPG256ADevice])
    layout = _saved_on(a, _offline(_tpg("COM3", serial="A50285BI")))
    moved = _offline(_tpg("COM7", serial="A50285BI"))
    if here:
        b._merge_found([moved])
    b.request_devices(layout)
    if here:
        assert _spin(qapp, lambda: b.is_active(moved.instance_id) and not b._pending)
    else:
        b = bench("b")                                    # B restarts, then it arrives
        b._merge_found([moved])
        b.add(moved.instance_id)
    assert moved.uuid == layout[0]["uuid"] and b.off == []


def test_the_same_bench_reopens_its_own_session(qapp, bench):
    """A's own session on A: its registry knows the uuid, the port-only device comes
    back switched on, under the same uuid, with its saved rate."""
    session = _saved_on(bench("a"), _offline(_tpg("COM3"), rate=4.0))
    a = bench("a")
    dev = _offline(_tpg("COM3"))
    a._merge_found([dev])
    a.request_devices(session)
    assert _spin(qapp, lambda: not a._pending and dev._rate_hz == 4.0)
    assert dev.uuid == session[0]["uuid"] and a.is_active(dev.instance_id) and a.off == []


@pytest.mark.parametrize("aliased", [False, True], ids=["adopted", "aliased"])
def test_what_an_older_version_took_on_stays(qapp, bench, tmp_path, aliased):
    """1.4.5 already gave B's instrument A's uuid, or noted A's as an alias of B's:
    the record is neither rewritten nor ignored."""
    layout = _saved_on(bench("a"), _offline(_tpg("COM3")))
    ua = layout[0]["uuid"]
    own = "u-b" if aliased else ua
    path = tmp_path / "b" / "registry.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "devices": {
        own: {"driver": "tpg256a", "hardware_id": "TPG256A:COM3", "friendly": "TPG 256 A"}},
        "aliases": {ua: own} if aliased else {}}, indent=2), encoding="utf-8")
    before = path.read_bytes()
    b = bench("b")
    dev = _offline(_tpg("COM3"))
    b._merge_found([dev])
    b.request_devices(layout)
    assert _spin(qapp, lambda: b.is_active(dev.instance_id) and not b._pending)
    assert dev.uuid == own and b.off == [] and path.read_bytes() == before


# -- the registry file is lost on the bench that saved the session -----------------------

def test_a_lost_registry_never_gives_the_uuid_back_unasked(qapp, bench, tmp_path, caplog):
    """A's registry.json is gone; its own session names COM3. Nothing on disk tells
    this from a second bench that got a copy of the data folder, where the instrument
    on COM3 is another one: the device is left off and named, the log keeps the uuid
    its earlier data is under. With the file back, everything is as before."""
    session = _saved_on(bench("a"), _offline(_tpg("COM3")))
    ua = session[0]["uuid"]
    path = tmp_path / "a" / "registry.json"
    backup = path.read_bytes()
    path.unlink()

    a = bench("a")
    dev = _offline(_tpg("COM3"))
    a._merge_found([dev])
    with caplog.at_level(logging.WARNING, logger="manager"):
        a.request_devices(session)
    assert not a.is_active(dev.instance_id) and a.off == [("TPG 256 A (COM3)", False)]
    assert ua in caplog.text and "TPG256A:COM3" in caplog.text
    a.add(dev.instance_id)
    assert dev.uuid not in (None, ua)                     # a new id, never a mix

    path.write_bytes(backup)
    a = bench("a")
    dev = _offline(_tpg("COM3"))
    a._merge_found([dev])
    a.request_devices(session)
    assert _spin(qapp, lambda: a.is_active(dev.instance_id) and dev.uuid == ua)


def _refuse_saves(monkeypatch, path, times):
    """The next ``times`` replacements of ``path`` fail (Windows: a virus scanner holds
    the file)."""
    real, left = os.replace, [times]

    def replace(src, dst):
        if str(dst) == str(path) and left[0] > 0:
            left[0] -= 1
            raise PermissionError(13, "in use")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", replace)


def test_a_failed_registry_save_is_made_up_for(qapp, bench, tmp_path, monkeypatch):
    """The save of a new device's uuid fails once. Nothing else is saved in the session,
    and the next start knows a port-only device by registry.json alone: the save is
    tried again when the app closes."""
    path = tmp_path / "a" / "registry.json"
    _refuse_saves(monkeypatch, path, 1)
    a = bench("a")
    session = _saved_on(a, _offline(_tpg("COM3")))
    assert not path.exists()
    a.stop()
    a = bench("a")
    dev = _offline(_tpg("COM3"))
    a._merge_found([dev])
    a.request_devices(session)
    assert _spin(qapp, lambda: a.is_active(dev.instance_id))
    assert dev.uuid == session[0]["uuid"] and a.off == []


def test_a_registry_that_saved_is_not_written_again(tmp_path):
    reg = DeviceRegistry(str(tmp_path / "registry.json"))
    reg.register(Fingerprint("tpg256a", "TPG256A:COM3"))
    os.unlink(reg.path)
    reg.save_pending()
    assert not os.path.exists(reg.path)


# -- the window ---------------------------------------------------------------------------

@pytest.fixture
def tpg_on_com3(monkeypatch):
    """Discovery finds one TPG without a USB serial on COM3 (no port is opened)."""
    monkeypatch.setattr(tpg256a.TPG256ADevice, "discover",
                        classmethod(lambda cls: [_offline(_tpg("COM3"))]))


def _layout_of_a(w, **extra):
    """Bench A's layout file: a chart of its TPG, and the TPG among its devices."""
    data = w._session_data()
    data["layout"] = {
        "panels": [{"id": "chart-9", "kind": "chart", "title": "Load lock", "state": {}}],
        "detectors": [], "processors": [], "default_sink": "chart-9",
        "routes": {"uuid-of-a/ch1": ["chart-9"]}}
    data["devices"] = [{"uuid": "uuid-of-a", "driver": "tpg256a",
                        "hardware_id": "TPG256A:COM3", "friendly": "TPG 256 A",
                        "options": {}, "rate_hz": 1.0, "sink_values": {}}]
    data.update(extra)
    return data


def _write(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return path


@pytest.mark.ui
def test_opening_another_benchs_layout_says_why_a_device_stays_off(
        qapp, make_window, tpg_on_com3):
    """File ▸ Open of A's layout on B: B's instrument on COM3 stays off, the status
    bar says why and what to do, and the chart keeps A's channel, also after B adds
    its own instrument, whose data goes under another key."""
    w = make_window()
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    path = _write(w._project_mgr.active.layout_path("From A"), _layout_of_a(w))
    w._open_layout(path)
    msg = w.statusBar().currentMessage()
    assert "Not switched on: TPG 256 A (COM3)" in msg and "🔌 Devices" in msg
    assert "problems" not in msg
    assert not w.manager.is_active("tpg:COM3") and w.manager._pending == {}

    w.manager.add("tpg:COM3", user=True)
    qapp.processEvents()
    mine = w.manager._active["tpg:COM3"].uuid
    assert mine != "uuid-of-a"
    assert w.dashboard.export_layout()["routes"] == {"uuid-of-a/ch1": ["chart-9"]}

    w.statusBar().clearMessage()
    w._open_layout(_write(w._project_mgr.active.layout_path("From A 2"), _layout_of_a(w)))
    msg = w.statusBar().currentMessage()
    assert "TPG 256 A (COM3) runs here under this computer's own id" in msg
    assert "Not switched on" not in msg and w.manager.is_active("tpg:COM3")


@pytest.mark.ui
def test_the_reason_is_not_hidden_by_the_opens_other_messages(
        qapp, make_window, tpg_on_com3):
    """Saved outputs of another device, or a panel that did not restore, are told in
    the same status bar: the devices left off are still named."""
    from ferrodac.devices.fake import FakePowerSupply
    w = make_window()
    psu = FakePowerSupply.discover()[0]
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    w.manager.add(psu.instance_id)
    entry = next(e for e in w.manager.export_active() if e["driver"] == "fake_psu")
    entry["sink_values"] = {"enable": True}
    data = _layout_of_a(w)
    data["devices"].append(entry)
    folder = w._project_mgr.active
    w._open_layout(_write(folder.layout_path("Outputs"), data))
    assert _spin(qapp, lambda: "Saved outputs not applied" in w.statusBar().currentMessage())
    assert "Not switched on: TPG 256 A (COM3)" in w.statusBar().currentMessage()

    data = _layout_of_a(w)
    data["layout"]["processors"] = [{"id": "nk1", "kind": "no_such_kind"}]
    w._open_layout(_write(folder.layout_path("Newer"), data))
    msg = w.statusBar().currentMessage()
    assert "Layout restored with problems" in msg and "no_such_kind" in msg
    assert "Not switched on: TPG 256 A (COM3)" in msg


@pytest.mark.ui
def test_a_start_after_the_registry_was_lost_says_so(
        qapp, make_window, tmp_path, tpg_on_com3):
    """The window restores this bench's own session without its registry: the TPG is
    off and the status bar names it at the start, not only the log."""
    w = make_window(app_dir=tmp_path / "app")
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    w.manager.add("tpg:COM3", user=True)
    ua = w.manager._active["tpg:COM3"].uuid
    w._write_session(w._working_path(), working=True)
    w.close()
    w = make_window(app_dir=tmp_path / "app")            # (a fresh, empty registry)
    assert _spin(qapp, lambda: "Not switched on: TPG 256 A (COM3)"
                 in w.statusBar().currentMessage())
    assert not w.manager.is_active("tpg:COM3")
    assert w.manager.registry.resolve(ua) is None


@pytest.mark.ui
def test_the_autosave_makes_up_for_a_failed_registry_save(
        qapp, make_window, tmp_path, tpg_on_com3, monkeypatch):
    """The session that names the uuid is not left without its registry record until
    the app closes: a crash would lose the uuid."""
    w = make_window()
    path = tmp_path / "registry.json"
    w.manager.registry.path = str(path)
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    _refuse_saves(monkeypatch, path, 1)
    w.manager.add("tpg:COM3", user=True)
    assert not path.exists()
    w._do_autosave()
    uuid = w.manager._active["tpg:COM3"].uuid
    assert uuid in json.loads(path.read_text(encoding="utf-8"))["devices"]


def _started_without_its_registry(qapp, make_window, app_dir):
    """The window of a bench that starts after its registry was lost, its TPG on COM3
    left off, at the moment the status bar first says so."""
    w = make_window(app_dir=app_dir)
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    w.manager.add("tpg:COM3", user=True)
    w._write_session(w._working_path(), working=True)
    w.close()
    w = make_window(app_dir=app_dir)
    assert _spin(qapp, lambda: OFF in w.statusBar().currentMessage())
    return w


OFF = "Not switched on: TPG 256 A (COM3)"


@pytest.mark.ui
def test_the_hubs_lines_at_the_start_do_not_hide_the_reason(
        qapp, make_window, tmp_path, tpg_on_com3, monkeypatch):
    """A bench that reconnects to its hub on launch: the hub client's lines come right
    after the restore, and every 2 s again while the hub does not answer. They replaced
    the reason within milliseconds, and the next autosave drops the device from the
    session, so no later start says it either."""
    from ferrodac.ui import app
    monkeypatch.setattr(app, "LEFT_OFF_MS", 2500, raising=False)
    w = _started_without_its_registry(qapp, make_window, tmp_path / "app")
    bar, t0, texts = w.statusBar(), time.monotonic(), []
    while time.monotonic() - t0 < 1.5:
        w.hub.status.emit("Cloud viewer: viewer disconnected: UNAVAILABLE")
        _spin(qapp, lambda: False, timeout=0.05)
        texts.append(bar.currentMessage())
    assert all(OFF in t for t in texts)
    assert "UNAVAILABLE" in texts[-1]                    # (behind it, not dropped)
    w.hub.status.emit("⚠ command failed: over-voltage lockout")
    assert _spin(qapp, lambda: bar.currentMessage()
                 == "⚠ command failed: over-voltage lockout")
    bar.clearMessage()                                   # (its time is up)
    assert OFF in bar.currentMessage()
    # not for ever: once it was on for its time, the hub's lines stand alone again
    assert _spin(qapp, lambda: OFF not in bar.currentMessage(), timeout=4.0)
    w.hub.status.emit("Cloud viewer: hub connected")
    assert _spin(qapp, lambda: bar.currentMessage() == "Cloud viewer: hub connected")
    bar.clearMessage()
    assert bar.currentMessage() == ""


@pytest.mark.ui
def test_the_reason_comes_back_after_the_starts_other_messages(
        qapp, make_window, tmp_path, tpg_on_com3):
    """A hub's newer layout loading or the project sync says its own line in the first
    seconds: the reason is back when that one is gone. Once the user has switched a
    device on it does not come back."""
    w = _started_without_its_registry(qapp, make_window, tmp_path / "app")
    bar = w.statusBar()
    w._restore_working_session(w._project_mgr.active, geometry=False, devices=False)
    assert bar.currentMessage().startswith("Loaded ")    # what _catch_up_open shows
    assert w._take_layout_notice() == ""
    bar.clearMessage()
    assert OFF in bar.currentMessage()
    bar.showMessage("Project sync: 1 change pulled", 100)
    assert _spin(qapp, lambda: OFF in bar.currentMessage())
    w.manager.add("tpg:COM3", user=True)
    bar.showMessage("something else")
    bar.clearMessage()
    assert bar.currentMessage() == ""


@pytest.mark.ui
def test_the_line_is_true_for_a_device_this_computer_knows(
        qapp, make_window, tpg_on_com3):
    """A layout file two PCs edit: A's chart, but the TPG's entry was written by B last,
    under B's uuid. On A the chart does show the TPG that runs here, and adding it
    gives it its old uuid back: neither may be denied."""
    w = make_window()
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    w.manager.add("tpg:COM3", user=True)
    ua = w.manager._active["tpg:COM3"].uuid
    data = _layout_of_a(w)
    data["layout"]["routes"] = {f"{ua}/ch1": ["chart-9"]}
    data["devices"][0]["uuid"] = "uuid-of-b"
    path = _write(w._project_mgr.active.layout_path("Shared"), data)
    w._open_layout(path)                                  # its TPG runs
    msg = w.statusBar().currentMessage()
    assert "runs here" not in msg and "Not switched on" not in msg

    w.manager.remove("tpg:COM3")
    assert _spin(qapp, lambda: "tpg:COM3" in w.manager._available)
    w._open_layout(path)                                  # …and off
    msg = w.statusBar().currentMessage()
    assert OFF in msg and msg.endswith("Add it with 🔌 Devices.")
    w.manager.add("tpg:COM3", user=True)
    assert w.manager._active["tpg:COM3"].uuid == ua

    # an output of the other bench's device in a route: that one is not this device's
    data["layout"]["routes"] = {f"{ua}/ch1": ["uuid-of-b#sen1"]}
    w._open_layout(_write(w._project_mgr.active.layout_path("Output"), data))
    assert "TPG 256 A (COM3) runs here under this computer's own id" in (
        w.statusBar().currentMessage())


@pytest.mark.ui
def test_the_line_tells_a_new_device_from_a_known_one(qapp, make_window):
    """Two devices left off, one with a uuid here: only the other gets a new one."""
    w = make_window()
    w._note_devices_left_off([("TPG 256 A (COM3)", False, "u1", True),
                              ("QMS 200 (COM5)", False, "u2", False)])
    assert ("Not switched on: TPG 256 A (COM3), QMS 200 (COM5)" in w._left_off_notice
            and "(one new here gets its own id; earlier data keeps the old one)"
            in w._left_off_notice)


@pytest.mark.ui
def test_a_colleagues_layout_opened_before_the_hub_link_fills_its_chart(
        qapp, make_window, tpg_on_com3):
    """Every start restores before the hub link is up, and a layout can be opened
    offline: the colleague's device arrives after the route to its channel. The chart
    stayed empty although the Sources panel showed live values."""
    w = make_window()
    asked = []
    w.dashboard._on_display = lambda key, panel: asked.append((key, panel.panel_id))
    w._open_layout(_write(w._project_mgr.active.layout_path("From A"), _layout_of_a(w)))
    chart = w.dashboard._panels["chart-9"]
    assert "uuid-of-a/ch1" not in chart.source_order()
    dev = ("uuid-of-a", "TPG 256 A", [("ch1", "Load lock", "float", "mbar"),
                                      ("ch2", "Chamber", "float", "mbar")])
    asked.clear()                                         # (the open asked too)
    w.dashboard.add_remote_device(*dev)
    assert chart.source_order() == ["uuid-of-a/ch1"]
    assert asked == [("uuid-of-a/ch1", "chart-9")]        # its history is read once
    w.dashboard.add_remote_device(*dev)                   # the catalog says it again
    assert len(asked) == 1


@pytest.mark.ui
def test_a_late_hub_channel_of_another_quantity_moves_to_its_own_chart(
        qapp, make_window):
    """One quantity per chart (Option B) holds for a route bound late too: the refused
    channel moves to a sibling chart instead of standing on a chart that hides it."""
    w = make_window()
    data = _layout_of_a(w)
    data["devices"] = []
    data["layout"]["routes"] = {"uuid-of-a/ch1": ["chart-9"], "uuid-of-c/t": ["chart-9"]}
    w._open_layout(_write(w._project_mgr.active.layout_path("Mixed"), data))
    w.dashboard.add_remote_device("uuid-of-a", "TPG", [("ch1", "P", "float", "mbar")])
    w.dashboard.add_remote_device("uuid-of-c", "Oven", [("t", "T", "float", "°C")])
    qapp.processEvents()
    routes = w.dashboard.export_layout()["routes"]
    assert routes["uuid-of-a/ch1"] == ["chart-9"]
    assert routes["uuid-of-c/t"] and "chart-9" not in routes["uuid-of-c/t"]
