"""Per-device lab-journal metadata + the descriptor merge (Qt-free)."""
import types


def _desc(**kw):
    base = dict(name="RGA", driver="qms", instance_id="i1", hardware_id="SN-1",
                model="Q200", firmware="1.2", manufacturer="Acme",
                cal_date="2026-01-01", cal_due="2027-01-01", cal_cert="C1",
                asset_tag=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_device_key_prefers_serial():
    from ferrodac.core.devicemeta import device_key
    assert device_key(_desc()) == "SN-1"
    assert device_key(_desc(hardware_id=None)) == "i1"   # falls back to instance id


def test_merge_descriptor_then_user_override(tmp_path):
    from ferrodac.core.devicemeta import DeviceMeta, device_key, merge_device_info
    d = _desc()
    meta = DeviceMeta(str(tmp_path / "dm.json"))
    info = merge_device_info(d, meta.get(device_key(d)))      # no user meta
    assert info["serial"] == "SN-1" and info["manufacturer"] == "Acme"
    assert info["cal_date"] == "2026-01-01" and info["asset_tag"] is None

    meta.set("SN-1", {"manufacturer": "Keithley", "asset_tag": "LAB-007",
                      "notes": "shared scope"})
    info2 = merge_device_info(d, meta.get("SN-1"))
    assert info2["manufacturer"] == "Keithley"               # user wins
    assert info2["serial"] == "SN-1"                         # descriptor kept (no override)
    assert info2["asset_tag"] == "LAB-007" and info2["notes"] == "shared scope"


def test_device_meta_persists_and_clears(tmp_path):
    from ferrodac.core.devicemeta import DeviceMeta
    p = str(tmp_path / "dm.json")
    DeviceMeta(p).set("SN-1", {"asset_tag": "X1", "junk": "ignored"})
    again = DeviceMeta(p)
    assert again.get("SN-1") == {"asset_tag": "X1"}          # only known fields, persisted
    again.set("SN-1", {})                                    # cleared → dropped
    assert DeviceMeta(p).get("SN-1") == {}


def test_base_device_accepts_and_reports_provenance():
    """BaseDevice must accept the lab-journal provenance kwargs (manufacturer,
    calibration, asset tag) and surface them in describe(). Regression: a driver
    passing these used to raise in discover() and silently vanish from the scan."""
    from ferrodac.core.base import BaseDevice
    from ferrodac.core.device import Interface
    dev = BaseDevice("i1", "Dev", Interface(kind="sim"), hardware_id="SN-9",
                     model="M1", manufacturer="Keithley", cal_date="2026-02-01",
                     cal_due="2027-02-01", cal_cert="C-9", asset_tag="LAB-1")
    d = dev.describe()
    assert d.manufacturer == "Keithley" and d.asset_tag == "LAB-1"
    assert d.cal_date == "2026-02-01" and d.cal_due == "2027-02-01"
    assert d.cal_cert == "C-9" and d.hardware_id == "SN-9"


def test_all_fake_devices_discover_without_raising():
    """Every discoverable built-in fake device still enumerates — guards the scan
    against a driver constructor that rejects a descriptor field (see above)."""
    import inspect
    import ferrodac.devices.fake as fake
    from ferrodac.core.device import Device
    found = 0
    for _name, cls in inspect.getmembers(fake, inspect.isclass):
        if issubclass(cls, Device) and cls is not Device \
                and getattr(cls, "discoverable", False):
            items = cls.discover()                # must not raise
            assert isinstance(items, list)
            found += 1
    assert found >= 3                              # gauge, thermometer, psu, rga, …


def test_sink_schema_check_flags_non_param_params():
    """A Sink whose params hold anything but Param is malformed (every consumer reads
    .unit/.minimum/.maximum/.options off params[0]). The dataclass does NOT raise (an
    out-of-tree driver building one at import must still load); the schema check the
    manager runs when a device is registered names the sink and the fix."""
    from ferrodac.core.device import Param, Sink, SinkKind, sink_schema_errors
    bad = Sink("x", "x", SinkKind.ENUM, params=("a",))      # constructs fine
    good = Sink("y", "y", SinkKind.ENUM, params=(Param("y", "str", options=("a",)),))
    (msg,) = sink_schema_errors([bad, good])
    assert "'x'" in msg and "Param" in msg
    assert sink_schema_errors([good, Sink("z", "z")]) == []
    # params that is not a tuple/list is malformed too: every consumer indexes
    # params[0], which a bare Param, a string or a generator does not support
    # (a string would index to its first character).
    for params in (Param("x", "str", options=("a",)),       # a bare Param, no tuple
                   "ab",                                     # a bare string
                   (Param("x", "str", options=("a",)) for _ in range(1))):  # generator
        (msg,) = sink_schema_errors([Sink("x", "x", SinkKind.ENUM, params=params), good])
        assert "'x'" in msg and "tuple or list" in msg and "Param(<id>" in msg
    # a list of Param items is well-formed, as is None (no params)
    assert sink_schema_errors(
        [Sink("w", "w", SinkKind.ENUM, params=[Param("w", "str", options=("a",))]),
         Sink("n", "n", params=None)]) == []


def test_builtin_fake_sinks_pass_the_schema_check():
    from ferrodac.core.device import sink_schema_errors
    from ferrodac.devices.fake import FakeGaugeController, FakePowerSupply, FakeRGA
    devs = [d for cls in (FakeGaugeController, FakePowerSupply, FakeRGA)
            for d in cls.discover()]
    assert any(d.describe().sinks for d in devs)
    for dev in devs:
        assert sink_schema_errors(dev.describe().sinks) == []
