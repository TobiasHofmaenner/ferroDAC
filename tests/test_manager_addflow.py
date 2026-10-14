"""add_user_device / on_forget — the MINTED (non-discovered) device add flow that
the Python-source feature rides on (manager-addflow unit).

All headless: a session QApplication only, no MainWindow. Pins:
  * add_user_device injects a minted device STRAIGHT into _active (it never passes
    through _available, which the discovery worker owns and would purge);
  * it onboards a data-plane uuid, and with user=True emits device_added (the
    curate trigger); user=False (a startup restore) stays silent;
  * the device's lane then connects + starts streaming on the engine;
  * remove() calls the device's on_forget() cleanup hook (so a removed source's
    saved def can't come back on restart) and is safe on drivers that lack it;
  * a user's rename is kept per machine in the registry and re-applied when the
    device is added again (rediscovery, restart, project switch); a driver's default
    name is never frozen into the registry, and a session's name only applies when
    the registry holds no user-set name (SP-5).
"""
import json
import time

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Source
from ferrodac.core.engine import Engine
from ferrodac.core.identity import DeviceRegistry, Fingerprint
from ferrodac.core.manager import DeviceManager


class _MintedDevice(BaseDevice):
    """A stand-in for PythonDevice: discoverable=False, minted by hand and
    handed to add_user_device rather than found by a scan."""

    driver = "test_minted"
    discoverable = False

    def __init__(self, iid="pysrc-1", name="Minted", hardware_id=None):
        super().__init__(iid, name, Interface("sim"), sources=[Source("v", "Value")],
                         hardware_id=hardware_id)
        self.connected = False
        self.forgot = False

    @classmethod
    def discover(cls):          # never discovered — minted only
        return []

    def _connect(self):
        self.connected = True

    def _read(self, source):
        return 1.0, 0

    def on_forget(self):        # the manager's remove() cleanup hook
        self.forgot = True


class _PlainDevice(_MintedDevice):
    """A driver WITHOUT on_forget — remove() must not choke on its absence."""
    on_forget = None            # shadow the hook so getattr(..., "on_forget") is None


def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def _settle(app, *mgrs):
    """Let every manager's queued device work (connect/disconnect) finish: a no-op
    op submitted behind it on each device lane completes only after it (FIFO)."""
    from ferrodac.core.devicelane import LaneOp
    marks = [lane.submit(LaneOp("check", run=lambda op: None))
             for m in mgrs for lane in list(m._lanes.values())]
    assert _spin(app, lambda: all(op.done.is_set() for op in marks))


def test_add_user_device_injects_active_and_curates(qapp):
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    added = []
    mgr.device_added.connect(added.append)

    dev = _MintedDevice()
    mgr.add_user_device(dev, user=True)

    iids = [d.instance_id for d in mgr.active_descriptors()]
    assert dev.instance_id in iids                  # straight into _active…
    assert dev.instance_id not in mgr._available    # …never parked in _available
    assert dev.uuid is not None                     # onboarded a data-plane uuid
    assert added == [dev.instance_id]               # user add → curate trigger

    # the worker connected the device and handed it to the engine to stream
    assert _spin(qapp, lambda: dev.connected and dev.instance_id in engine._devices)
    engine.shutdown()


def test_restore_is_silent(qapp):
    mgr = DeviceManager([], engine=None, registry=None)
    added = []
    mgr.device_added.connect(added.append)

    mgr.add_user_device(_MintedDevice("pysrc-2"), user=False)   # a restore
    assert added == []                              # never auto-curates on restore
    assert "pysrc-2" in [d.instance_id for d in mgr.active_descriptors()]


def test_add_user_device_is_idempotent(qapp):
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _MintedDevice("pysrc-4")
    mgr.add_user_device(dev, user=True)
    mgr.add_user_device(dev, user=True)             # second add is a no-op
    iids = [d.instance_id for d in mgr.active_descriptors()]
    assert iids.count("pysrc-4") == 1


def test_remove_calls_on_forget(qapp):
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    dev = _MintedDevice("pysrc-3")
    mgr.add_user_device(dev, user=True)
    assert _spin(qapp, lambda: dev.connected)

    mgr.remove(dev.instance_id)
    assert dev.forgot is True                       # saved def dropped on explicit remove
    assert "pysrc-3" not in [d.instance_id for d in mgr.active_descriptors()]
    engine.shutdown()


def test_device_tag_channel_wired_on_add(qapp):
    """A device added to the manager gets a tag channel (DESIGN §7.3): its emit_tag
    reaches DeviceManager.device_tag. Before it is wired, emit_tag is a safe no-op."""
    mgr = DeviceManager([], engine=None, registry=None)
    got = []
    mgr.device_tag.connect(got.append)

    dev = _MintedDevice("pysrc-tag")
    dev.emit_tag(object())                           # no sink yet → safe no-op, no crash
    assert got == []

    mgr.add_user_device(dev, user=True)
    assert dev._tag_sink is not None                 # manager injected the device→tag sink
    sentinel = object()
    dev.emit_tag(sentinel)                           # device raises a tag…
    qapp.processEvents()
    assert got == [sentinel]                          # …it reached the manager's device_tag


def test_device_prompt_channel_wired_on_add(qapp):
    """A device added to the manager gets a request channel (core.interaction): its ask()
    reaches DeviceManager.device_prompt, carrying BOTH the Prompt and the on_response
    callback. Before it is wired, ask() is a safe no-op — the tag channel's twin."""
    from ferrodac.core.interaction import Prompt

    mgr = DeviceManager([], engine=None, registry=None)
    got = []
    mgr.device_prompt.connect(lambda pr, cb: got.append((pr, cb)))

    dev = _MintedDevice("pysrc-prompt")
    dev.ask(Prompt("d", "?"), lambda a: None)        # no sink yet → safe no-op, no crash
    assert got == []

    mgr.add_user_device(dev, user=True)
    assert dev._prompt_sink is not None              # manager injected the device→prompt sink
    prompt = Prompt(dev.data_id, "Retract the arm?")
    cb = lambda a: None                              # noqa: E731 — the driver's response cb
    dev.ask(prompt, cb)                              # device raises a request…
    qapp.processEvents()
    assert got == [(prompt, cb)]                     # …it reached device_prompt with its callback


def test_device_prompt_withdraw_channel_wired_on_add(qapp):
    """A device also gets a WITHDRAW channel: withdraw_prompt(id) reaches
    DeviceManager.device_prompt_withdrawn — the device resolved its own prompt (?DONE) and the
    app retires it from the inbox. Safe no-op before it is wired (the prompt channel's twin)."""
    mgr = DeviceManager([], engine=None, registry=None)
    got = []
    mgr.device_prompt_withdrawn.connect(got.append)

    dev = _MintedDevice("pysrc-wd")
    dev.withdraw_prompt("x")                          # no sink yet → safe no-op, no crash
    assert got == []

    mgr.add_user_device(dev, user=True)
    assert dev._prompt_withdraw_sink is not None      # manager injected the withdraw sink
    dev.withdraw_prompt("prompt-uuid-1")
    qapp.processEvents()
    assert got == ["prompt-uuid-1"]                   # …it reached device_prompt_withdrawn


def test_remove_emits_device_removed_for_prompt_withdrawal(qapp):
    """remove() announces the device's ids on device_removed so the app can withdraw its
    open requests (core.interaction) — carries (uuid, instance_id)."""
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    dev = _MintedDevice("pysrc-rm")
    mgr.add_user_device(dev, user=True)
    assert _spin(qapp, lambda: dev.connected)

    seen = []
    mgr.device_removed.connect(seen.append)
    mgr.remove(dev.instance_id)
    assert seen == [(getattr(dev, "uuid", None), "pysrc-rm")]
    engine.shutdown()


def test_remove_without_hook_is_safe(qapp):
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    dev = _PlainDevice("plain-1")
    mgr.add_user_device(dev, user=True)
    assert _spin(qapp, lambda: dev.connected)

    mgr.remove(dev.instance_id)                     # no on_forget → must not raise
    assert "plain-1" not in [d.instance_id for d in mgr.active_descriptors()]
    engine.shutdown()


# -- device names: per machine, in the registry (SP-5) ------------------------------

def test_rename_survives_rediscovery(qapp):
    """A rename is stored in the (per-machine) registry: a FRESH driver instance of the
    same instrument, added by another manager on that registry (a restart, a
    rediscovery), comes up with the user's name, set before active_changed fires."""
    reg = DeviceRegistry(None)
    mgr1 = DeviceManager([], engine=None, registry=reg)
    dev1 = _MintedDevice("sim:cryo:1", name="Fake Sensor", hardware_id="CRYO-0001")
    mgr1.add_user_device(dev1, user=False)
    mgr1.rename(dev1.instance_id, "Cryostat sensor")
    assert reg.user_friendly(dev1.uuid) == "Cryostat sensor"

    mgr2 = DeviceManager([], engine=None, registry=reg)
    dev2 = _MintedDevice("sim:cryo:1", name="Fake Sensor", hardware_id="CRYO-0001")
    names_at_emit = []
    mgr2.active_changed.connect(lambda: names_at_emit.append(dev2.name))
    mgr2._merge_found([dev2])                       # rediscovered…
    mgr2.add(dev2.instance_id)                      # …and activated
    assert dev2.uuid == dev1.uuid
    assert dev2.name == "Cryostat sensor"
    assert names_at_emit and names_at_emit[0] == "Cryostat sensor"

    # the minted-device path re-applies it too
    mgr3 = DeviceManager([], engine=None, registry=reg)
    dev3 = _MintedDevice("sim:cryo:1", name="Fake Sensor", hardware_id="CRYO-0001")
    mgr3.add_user_device(dev3, user=False)
    assert dev3.name == "Cryostat sensor"
    _settle(qapp, mgr1, mgr2, mgr3)


def test_register_does_not_overwrite_existing_friendly():
    reg = DeviceRegistry(None)
    fp = Fingerprint("test_minted", "HW-1")
    uid = reg.register(fp, friendly="A")
    assert reg.register(fp, friendly="X") == uid
    assert reg.friendly_for(uid) == "A"            # the first contact's name is kept
    assert reg.user_friendly(uid) is None          # …and it is not a user-set name


def test_driver_default_not_frozen(qapp):
    """A record whose friendly is a driver DEFAULT (no friendly_user flag) never renames
    the device: a dynamic default ('… (host2)') shows as the driver builds it."""
    reg = DeviceRegistry(None)
    uid = reg.register(Fingerprint("test_minted", "HW-A"), friendly="A (host1)")
    mgr = DeviceManager([], engine=None, registry=reg)
    dev = _MintedDevice("sim:a:1", name="A (host2)", hardware_id="HW-A")
    mgr.add_user_device(dev, user=False)
    assert dev.uuid == uid
    assert dev.name == "A (host2)"
    assert reg.user_friendly(uid) is None
    _settle(qapp, mgr)


def _entry(dev, uid, friendly, **extra):
    fp = dev.fingerprint
    e = {"uuid": uid, "driver": fp.driver, "hardware_id": fp.hardware_id,
         "friendly": friendly, "options": {}, "rate_hz": None, "sink_values": {}}
    e.update(extra)
    return e


def test_session_name_applies_only_without_user_name(qapp):
    """A session's name is a fallback: it applies (and becomes this machine's name)
    only on first contact, when the registry holds no user-set name. A user name in
    the registry wins over the session's."""
    # first contact: an empty registry opens a session carrying a user-set name
    reg = DeviceRegistry(None)
    mgr = DeviceManager([], engine=None, registry=reg)
    dev = _MintedDevice("sim:t:1", name="Fake Temp", hardware_id="T-0001")
    mgr._merge_found([dev])                          # discovered, not yet active
    try:
        mgr.request_devices([_entry(dev, "u-session", "Cryo T", friendly_user=True)])
        assert _spin(qapp, lambda: not mgr._pending)
        assert dev.uuid == "u-session"
        assert dev.name == "Cryo T"
        assert reg.user_friendly("u-session") == "Cryo T"   # this machine's name now
        _settle(qapp, mgr)
    finally:
        mgr.stop()

    # the registry already holds a user name: it wins over the session's
    reg = DeviceRegistry(None)
    dev = _MintedDevice("sim:t:1", name="Fake Temp", hardware_id="T-0001")
    uid = reg.register(dev.fingerprint, friendly=dev.name)
    reg.set_friendly(uid, "Chamber T")
    mgr = DeviceManager([], engine=None, registry=reg)
    mgr._merge_found([dev])
    try:
        mgr.request_devices([_entry(dev, uid, "Cryo T", friendly_user=True)])
        assert _spin(qapp, lambda: not mgr._pending)
        assert dev.name == "Chamber T"
        assert reg.user_friendly(uid) == "Chamber T"
        _settle(qapp, mgr)
    finally:
        mgr.stop()

    # a session whose name was only the driver default (or an older session without
    # the flag) does not rename the device
    reg = DeviceRegistry(None)
    mgr = DeviceManager([], engine=None, registry=reg)
    dev = _MintedDevice("sim:t:1", name="Fake Temp", hardware_id="T-0001")
    mgr.add_user_device(dev, user=False)
    mgr.request_devices([_entry(dev, dev.uuid, "Old default")])
    assert mgr._pending == {}
    assert dev.name == "Fake Temp"
    assert reg.user_friendly(dev.uuid) is None
    _settle(qapp, mgr)


def test_export_marks_user_set_names(qapp):
    reg = DeviceRegistry(None)
    mgr = DeviceManager([], engine=None, registry=reg)
    dev = _MintedDevice("sim:e:1", name="Default", hardware_id="E-1")
    mgr.add_user_device(dev, user=False)
    assert mgr.export_active()[0]["friendly_user"] is False
    mgr.rename(dev.instance_id, "Mine")
    out = mgr.export_active()[0]
    assert out["friendly"] == "Mine" and out["friendly_user"] is True
    _settle(qapp, mgr)


def test_registry_persists_friendly_user(tmp_path):
    path = str(tmp_path / "registry.json")
    reg = DeviceRegistry(path)
    fp = Fingerprint("test_minted", "HW-P")
    uid = reg.register(fp, friendly="Default")
    reg.set_friendly(uid, "Cryostat sensor")
    reg.set_friendly("no-such-uuid", "x")           # unknown uuid: a no-op
    again = DeviceRegistry(path)
    assert again.user_friendly(uid) == "Cryostat sensor"
    assert again.friendly_for(uid) == "Cryostat sensor"
    assert not again.known("no-such-uuid")

    # a registry.json written before the flag existed: no user-set names
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"version": 1, "devices": {
        "u1": {"driver": fp.driver, "hardware_id": fp.hardware_id, "friendly": "PSU"}}}))
    assert DeviceRegistry(str(old)).user_friendly("u1") is None


class _BadSinkDevice(_MintedDevice):
    """An out-of-tree-style driver declaring an ENUM sink with bare-string params
    (not Param) — a malformed schema every sink consumer chokes on."""

    driver = "test_bad_sink"

    def __init__(self, iid="bad-1"):
        super().__init__(iid, name="Bad")
        from ferrodac.core.device import Sink, SinkKind
        self._sinks = [Sink("mode", "Mode", SinkKind.ENUM, params=("a", "b"))]


def test_registration_reports_malformed_sink_schema(qapp, caplog):
    """The schema is checked when the manager registers (onboards) a device: a
    malformed sink is logged as a clear ERROR naming the device, the sink and the fix,
    on both add paths. The device is still activated — the port builder and the hub
    agent isolate its descriptor (no raise out of the dataclass or the add)."""
    import logging
    mgr = DeviceManager([], engine=None, registry=None)
    with caplog.at_level(logging.ERROR, logger="manager"):
        dev = _BadSinkDevice("bad-1")
        mgr.add_user_device(dev, user=False)
        found = _BadSinkDevice("bad-2")
        mgr._merge_found([found])
        mgr.add(found.instance_id)
    errs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errs) == 2
    for iid, msg in zip(("bad-1", "bad-2"), errs, strict=True):
        assert iid in msg and "'mode'" in msg and "Param" in msg
    iids = {d.instance_id for d in mgr.active_descriptors()}
    assert {"bad-1", "bad-2"} <= iids
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="manager"):
        mgr.add_user_device(_MintedDevice("good-1"), user=False)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    _settle(qapp, mgr)
