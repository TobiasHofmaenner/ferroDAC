"""Device identity across machines (M2): adopting a session's (uuid, fingerprint)
never re-points a fingerprint this machine already onboarded.

Two registries stand for two machines that onboarded the SAME instrument (one
fingerprint) and so minted two different uuids. Opening the other machine's layout
adopts its uuid: the local uuid must stay the instrument's identity (re-mapping it
would split the instrument's history across two identities for good), and the foreign
uuid is kept only as an alias that resolves to the local device.
"""
import json
import time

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
