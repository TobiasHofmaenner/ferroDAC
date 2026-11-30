"""Device identity across machines (M2): adopting a session's (uuid, fingerprint)
never re-points a fingerprint this machine already onboarded.

Two registries stand for two machines that onboarded the SAME instrument (one
fingerprint) and so minted two different uuids. Opening the other machine's layout
adopts its uuid: the local uuid must stay the instrument's identity (re-mapping it
would split the instrument's history across two identities for good), and the foreign
uuid is kept only as an alias that resolves to the local device.

One machine, two instruments behind one hardware id (AVD-12): the second one added
gets its own uuid (a port-scoped fingerprint), and a driver's legacy hardware id
(the camera's truncated one) is re-keyed to the new id, keeping its uuid.
"""
import json
import logging
import time

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, RateControl, RateMode, Source
from ferrodac.core.identity import DeviceRegistry, Fingerprint
from ferrodac.core.manager import DeviceManager
from ferrodac.devices.fake import FakePowerSupply

FP = Fingerprint("fake.psu", "SIM-PSU-0001")


def _two_machines(tmp_path):
    """(registry A, uuid A, registry B, uuid B): both onboarded FP, B persisted."""
    a = DeviceRegistry(str(tmp_path / "a" / "registry.json"))
    b = DeviceRegistry(str(tmp_path / "b" / "registry.json"))
    ua = a.register(FP, friendly="PSU on A")
    ub = b.register(FP, friendly="PSU on B")
    assert ua != ub
    return a, ua, b, ub


def test_adopt_does_not_remap_an_onboarded_fingerprint(tmp_path):
    _a, ua, b, ub = _two_machines(tmp_path)
    b.adopt(ua, FP, "PSU on A")
    assert b.uuid_for(FP) == ub                 # the local identity is kept
    assert b.register(FP) == ub                 # the next onboarding still mints ub
    assert b.fingerprint_for(ub) == FP
    assert not b.known(ua)                      # the foreign uuid is no identity here
    assert b.resolve(ua) == ub                  # ...only an alias to the local device
    assert b.resolve(ub) == ub


def test_adopt_alias_survives_a_restart(tmp_path):
    """The split used to become permanent on reload: the adopted record was loaded
    last, so it won the fingerprint and the next onboarding minted the foreign uuid."""
    _a, ua, b, ub = _two_machines(tmp_path)
    b.adopt(ua, FP, "PSU on A")
    b2 = DeviceRegistry(b.path)
    assert b2.uuid_for(FP) == ub
    assert b2.register(FP) == ub
    assert b2.resolve(ua) == ub
    with open(b.path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert list(data["devices"]) == [ub]        # one record per instrument
    assert data["aliases"] == {ua: ub}


def test_adopt_of_a_never_onboarded_fingerprint_takes_the_session_uuid(tmp_path):
    """A device this machine never onboarded keeps the session's uuid, so the
    instrument has one identity across machines."""
    a = DeviceRegistry(str(tmp_path / "a" / "registry.json"))
    ua = a.register(FP)
    c = DeviceRegistry(str(tmp_path / "c" / "registry.json"))
    c.adopt(ua, FP, "PSU on A")
    assert c.uuid_for(FP) == ua
    assert c.known(ua)
    assert c.resolve(ua) == ua
    assert c.register(FP) == ua
    assert DeviceRegistry(c.path).uuid_for(FP) == ua


def test_resolve_unknown_uuid_is_none():
    assert DeviceRegistry().resolve("no-such-uuid") is None


def test_registry_without_aliases_loads(tmp_path):
    """A registry.json written before aliases existed still loads."""
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"version": 1, "devices": {
        "u1": {"driver": FP.driver, "hardware_id": FP.hardware_id, "friendly": ""}}}))
    reg = DeviceRegistry(str(path))
    assert reg.uuid_for(FP) == "u1"
    assert reg.resolve("u1") == "u1"


# -- two machines exchanging a layout (export_active -> request_devices) -------------

def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def _layout_from_machine_a(reg_a):
    """Machine A's saved devices: its PSU (uuid A) at 2 Hz."""
    mgr = DeviceManager([], registry=reg_a)
    dev = FakePowerSupply.discover()[0]
    dev.set_uuid(reg_a.register(dev.fingerprint, friendly=dev.name))
    mgr._active[dev.instance_id] = dev
    mgr.set_rate(dev.instance_id, 2.0)
    return mgr.export_active()


def test_layout_from_another_machine_keeps_the_local_uuid(qapp, tmp_path):
    """B opens A's layout while its own PSU is discovered but not active: the PSU is
    activated under B's uuid (not A's), A's saved rate is applied to it, and B's
    registry still maps the fingerprint to B's uuid after a restart."""
    reg_a = DeviceRegistry(str(tmp_path / "a" / "registry.json"))
    devices = _layout_from_machine_a(reg_a)
    ua = devices[0]["uuid"]
    reg_b = DeviceRegistry(str(tmp_path / "b" / "registry.json"))
    dev = FakePowerSupply.discover()[0]
    ub = reg_b.register(dev.fingerprint)
    assert ub != ua

    mgr = DeviceManager([], registry=reg_b)
    mgr._merge_found([dev])                                 # discovered, not yet active
    try:
        mgr.request_devices(devices)
        assert _spin(qapp, lambda: not mgr._pending and dev._rate_hz == 2.0)
        assert dev.uuid == ub                               # NOT re-identified as A's
        assert mgr.instance_for_uuid(ub) == dev.instance_id
        assert DeviceRegistry(reg_b.path).uuid_for(dev.fingerprint) == ub
    finally:
        mgr.stop()


def test_layout_from_another_machine_configures_an_active_device(qapp, tmp_path):
    """The PSU is already active under B's uuid when A's layout opens: the foreign
    uuid resolves to it through the alias, so the entry resolves at once and A's
    saved rate is applied (on the device's lane)."""
    reg_a = DeviceRegistry()
    devices = _layout_from_machine_a(reg_a)
    reg_b = DeviceRegistry()
    mgr = DeviceManager([], registry=reg_b)
    dev = FakePowerSupply.discover()[0]
    dev.set_uuid(reg_b.register(dev.fingerprint, friendly=dev.name))
    mgr._active[dev.instance_id] = dev
    try:
        mgr.request_devices(devices)
        assert mgr._pending == {}
        assert _spin(qapp, lambda: dev._rate_hz == 2.0)
        assert reg_b.uuid_for(dev.fingerprint) == dev.uuid
    finally:
        mgr.stop()


# -- several instruments behind one hardware id (AVD-12) -----------------------------
# On Linux every port of an FT2232/FT4232 reports the adapter's USB serial, so the TPG
# and QMS drivers built ONE hardware_id for the instruments behind its ports, and the
# camera cut its id to 24 characters, which two identical Windows webcams share. The
# registry then handed every such device the same uuid, and a remote command for one
# reached whichever was active first (instance_for_uuid).

ADAPTER_HW = "TPG256A:FT4XYZ"
# Windows camera ids: the first 24 characters are the same for two identical cameras
CAM_1 = r"\\?\usb#vid_046d&pid_0825&mi_00#7&1a2b3c4d&0&0000#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"
CAM_2 = r"\\?\usb#vid_046d&pid_0825&mi_00#7&9f8e7d6c&0&0000#{e5323777-f976-4f5b-9b55-b94699c46e44}\global"


class _SharedIdDevice(BaseDevice):
    """An instrument whose driver-built hardware_id it shares with a sibling (one
    port of a multi-port adapter); ``legacy`` stands in for a driver that used to
    build a different id for it (the camera's truncated one)."""

    driver = "tpg256a"
    discoverable = False

    def __init__(self, iid, hardware_id=ADAPTER_HW, legacy=(), driver=None):
        super().__init__(iid, "TPG 256 A", Interface("rs232"),
                         sources=[Source("ch1", "CH1")], hardware_id=hardware_id,
                         rate=RateControl(mode=RateMode.SETTABLE, native_hz=1.0,
                                          default_hz=1.0, min_hz=0.1, max_hz=5.0))
        if driver:
            self.driver = driver
        self.legacy_hardware_ids = tuple(legacy)

    @classmethod
    def discover(cls):
        return []

    def _connect(self):
        pass

    def _read(self, source):
        return 1.0, 0


def _stop(app, *mgrs):
    for m in mgrs:
        m.stop()
    app.processEvents()


def test_duplicate_fingerprint_gets_distinct_uuid(qapp, tmp_path):
    reg = DeviceRegistry(str(tmp_path / "r.json"))
    mgr = DeviceManager([], engine=None, registry=reg)
    a, b = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    try:
        mgr.add_user_device(a, user=False)
        mgr.add_user_device(b, user=False)
        assert a.uuid and b.uuid and a.uuid != b.uuid
        assert a.fingerprint == Fingerprint("tpg256a", ADAPTER_HW)     # first: as before
        assert b.fingerprint == Fingerprint("tpg256a", f"{ADAPTER_HW}#tpg:/dev/ttyUSB1")
        assert reg.fingerprint_for(b.uuid) == b.fingerprint
        assert reg.uuid_for(b.fingerprint) == b.uuid
        # a remote command addressed to b's uuid reaches b, not the first match
        assert mgr.instance_for_uuid(a.uuid) == a.instance_id
        assert mgr.instance_for_uuid(b.uuid) == b.instance_id
        assert b.describe().hardware_id == ADAPTER_HW     # the instrument's own id stays
        # the session records the identity each device got
        fps = {e["uuid"]: e["hardware_id"] for e in mgr.export_active()}
        assert fps == {a.uuid: ADAPTER_HW, b.uuid: f"{ADAPTER_HW}#tpg:/dev/ttyUSB1"}
    finally:
        _stop(qapp, mgr)


def test_duplicate_fingerprint_logs_a_warning(qapp, caplog):
    mgr = DeviceManager([], engine=None, registry=DeviceRegistry())
    a, b = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    try:
        with caplog.at_level("WARNING", logger="manager"):
            mgr.add_user_device(a, user=False)
            assert not caplog.records
            mgr._merge_found([b])
            mgr.add(b.instance_id)                     # the discovery add path too
        assert b.uuid != a.uuid
        assert any("tpg:/dev/ttyUSB1" in r.getMessage() for r in caplog.records)
    finally:
        _stop(qapp, mgr)


def test_port_scoped_identity_is_stable_across_restart(qapp, tmp_path):
    path = str(tmp_path / "r.json")
    mgr1 = DeviceManager([], engine=None, registry=DeviceRegistry(path))
    a1, b1 = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    mgr1.add_user_device(a1, user=False)
    mgr1.add_user_device(b1, user=False)
    assert a1.uuid != b1.uuid
    _stop(qapp, mgr1)

    # a restart: a new manager on the reloaded registry, fresh driver objects
    mgr2 = DeviceManager([], engine=None, registry=DeviceRegistry(path))
    a2, b2 = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    try:
        mgr2._merge_found([a2, b2])
        mgr2.add(a2.instance_id)
        mgr2.add(b2.instance_id)
        assert (a2.uuid, b2.uuid) == (a1.uuid, b1.uuid)
        assert b2.fingerprint == b1.fingerprint
    finally:
        _stop(qapp, mgr2)

    # the port that got its own identity keeps it whichever port is added first
    mgr3 = DeviceManager([], engine=None, registry=DeviceRegistry(path))
    a3, b3 = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    try:
        mgr3.add_user_device(b3, user=False)
        mgr3.add_user_device(a3, user=False)
        assert (a3.uuid, b3.uuid) == (a1.uuid, b1.uuid)
    finally:
        _stop(qapp, mgr3)


def test_port_scoped_identity_restores_from_a_session(qapp):
    """A session names the second port by its port-scoped fingerprint: a restore finds
    that port among the discovered devices (whose own fingerprint is the shared one)
    and each saved entry lands on its own port."""
    reg = DeviceRegistry()
    mgr1 = DeviceManager([], engine=None, registry=reg)
    a1, b1 = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    mgr1.add_user_device(a1, user=False)
    mgr1.add_user_device(b1, user=False)
    mgr1.set_rate(b1.instance_id, 0.5)
    _spin(qapp, lambda: b1._rate_hz == 0.5)
    session = mgr1.export_active()
    _stop(qapp, mgr1)

    mgr2 = DeviceManager([], engine=None, registry=reg)
    a2, b2 = _SharedIdDevice("tpg:/dev/ttyUSB0"), _SharedIdDevice("tpg:/dev/ttyUSB1")
    try:
        mgr2._merge_found([b2, a2])                    # discovered, the 2nd port first
        mgr2.request_devices(session)
        assert _spin(qapp, lambda: not mgr2._pending and b2._rate_hz == 0.5)
        assert (a2.uuid, b2.uuid) == (a1.uuid, b1.uuid)
        assert a2._rate_hz != 0.5                      # b's saved rate went to b only
    finally:
        _stop(qapp, mgr2)


def test_registry_alias_migrates_truncated_camera_id(tmp_path):
    path = str(tmp_path / "r.json")
    legacy = Fingerprint("camera", CAM_1[:24])
    assert CAM_2[:24] == CAM_1[:24]
    reg = DeviceRegistry(path)
    old = reg.register(legacy, friendly="Webcam")      # what the truncating driver minted

    fp1 = Fingerprint("camera", CAM_1)
    assert reg.register(fp1, aliases=(legacy,)) == old  # re-keyed, the uuid kept
    assert reg.fingerprint_for(old) == fp1
    assert reg.uuid_for(legacy) is None
    assert reg.friendly_for(old) == "Webcam"

    fp2 = Fingerprint("camera", CAM_2)                  # the identical second camera
    new = reg.register(fp2, aliases=(Fingerprint("camera", CAM_2[:24]),))
    assert new != old

    reloaded = DeviceRegistry(path)
    assert reloaded.uuid_for(fp1) == old
    assert reloaded.uuid_for(fp2) == new
    assert reloaded.uuid_for(legacy) is None


def test_registry_alias_of_an_active_device_is_not_taken():
    reg = DeviceRegistry()
    legacy = Fingerprint("camera", CAM_1[:24])
    old = reg.register(legacy)
    fp1 = Fingerprint("camera", CAM_1)
    new = reg.register(fp1, aliases=(legacy,), is_active=lambda u: u == old)
    assert new != old
    assert reg.fingerprint_for(old) == legacy            # the live device's record stays


def test_manager_migrates_a_legacy_hardware_id(qapp):
    """Two identical cameras, the first onboarded under the old truncated id: the
    first one added keeps that uuid (its record is re-keyed to the full id), the
    second gets its own."""
    reg = DeviceRegistry()
    old = reg.register(Fingerprint("camera", CAM_1[:24]))
    mgr = DeviceManager([], engine=None, registry=reg)
    c1 = _SharedIdDevice("cam:1", hardware_id=CAM_1, legacy=(CAM_1[:24],), driver="camera")
    c2 = _SharedIdDevice("cam:2", hardware_id=CAM_2, legacy=(CAM_2[:24],), driver="camera")
    try:
        mgr.add_user_device(c1, user=False)
        mgr.add_user_device(c2, user=False)
        assert c1.uuid == old
        assert c2.uuid not in (None, old)
        assert reg.fingerprint_for(old) == Fingerprint("camera", CAM_1)
        assert c2.fingerprint == Fingerprint("camera", CAM_2)
    finally:
        _stop(qapp, mgr)


def test_restore_finds_a_device_by_its_legacy_hardware_id(qapp):
    """A session saved before the camera stopped truncating its id names the old
    fingerprint: the restore still finds the camera, which keeps the session's uuid."""
    reg = DeviceRegistry()
    old = reg.register(Fingerprint("camera", CAM_1[:24]))
    mgr = DeviceManager([], engine=None, registry=reg)
    cam = _SharedIdDevice("cam:1", hardware_id=CAM_1, legacy=(CAM_1[:24],), driver="camera")
    try:
        mgr._merge_found([cam])
        mgr.request_devices([{"uuid": old, "driver": "camera",
                              "hardware_id": CAM_1[:24], "options": {}}])
        assert _spin(qapp, lambda: not mgr._pending)
        assert cam.uuid == old
        assert reg.fingerprint_for(old) == Fingerprint("camera", CAM_1)
    finally:
        _stop(qapp, mgr)


def test_camera_hardware_id_not_truncated():
    from ferrodac.devices.camera import CameraDevice
    dev = CameraDevice(None, [], "cam:" + CAM_1, "Cam")
    assert dev.describe().hardware_id == CAM_1
    assert dev.fingerprint == Fingerprint("camera", CAM_1)
    assert dev.legacy_hardware_ids == (CAM_1[:24],)
    short = CameraDevice(None, [], "cam:/dev/video0", "Cam")
    assert short.describe().hardware_id == "/dev/video0"
    assert short.legacy_hardware_ids == ()


def test_corrupt_registry_is_quarantined(tmp_path, caplog):
    """An unreadable registry.json is moved aside (registry.json.corrupt-*) and
    logged as an ERROR before the registry starts empty, so the first save
    cannot overwrite the only copy of the uuid mapping."""
    path = tmp_path / "registry.json"
    path.write_text("{not json")
    with caplog.at_level(logging.ERROR, logger="ferrodac.core.identity"):
        reg = DeviceRegistry(str(path))
    assert reg.uuid_for(FP) is None and not reg.known("u1")
    assert any(r.levelno == logging.ERROR and r.exc_info for r in caplog.records)
    aside = [p for p in tmp_path.iterdir() if p.name.startswith("registry.json.corrupt-")]
    assert len(aside) == 1 and aside[0].read_text() == "{not json"
    assert not path.exists()
    reg.register(FP)                             # a save now writes a fresh file
    assert path.exists() and aside[0].read_text() == "{not json"


def test_unmovable_corrupt_registry_is_never_saved_over(tmp_path, caplog, monkeypatch):
    """When an unreadable registry.json cannot be moved aside it stays at its
    path, so saves are off for the session: a register()/adopt()/set_friendly()
    keeps working in memory but never overwrites the only copy."""
    import ferrodac.core.identity as identity
    monkeypatch.setattr(identity, "quarantine", lambda path: None)
    path = tmp_path / "registry.json"
    path.write_text("{not json")
    with caplog.at_level(logging.ERROR, logger="ferrodac.core.identity"):
        reg = DeviceRegistry(str(path))
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and "saves are off" in errors[0].getMessage()
    uid = reg.register(FP, friendly="PSU")
    reg.set_friendly(uid, "renamed")
    reg.adopt("foreign", Fingerprint("fake.psu", "OTHER"))
    assert reg.uuid_for(FP) == uid and reg.known("foreign")   # in memory
    assert path.read_text() == "{not json"
    assert not (tmp_path / "registry.json.tmp").exists()
