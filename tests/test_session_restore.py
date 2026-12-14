"""Session restore never writes saved sink values (SP-2).

Restore (app start, project switch, layout open, hub restore, the project.switch verb)
applies a device's saved options and rate only. Its saved sink values are remembered
by the DeviceManager and written ONLY by an explicit apply_saved_outputs: setpoints and
enums first, toggles last, sequentially on one worker thread, with a per-sink result.

Headless: a session QApplication only, no MainWindow. The fake PSU's ``_write`` is
replaced by a recorder of (sink_id, value, thread name).
"""
import threading
import time

from ferrodac.core.device import Option
from ferrodac.core.identity import DeviceRegistry
from ferrodac.core.manager import DeviceManager
from ferrodac.devices.fake import FakePowerSupply


def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def _psu(writes, fail=()):
    """A FakePowerSupply with one choice option ("mode") whose _write records every
    hardware write; sinks listed in ``fail`` raise instead."""
    dev = FakePowerSupply.discover()[0]
    dev._options.append(Option("mode", "Mode", choices=(("a", "A"), ("b", "B")), value="a"))
    dev._option_values["mode"] = "a"

    def _record(sink, value):
        writes.append((sink.id, value, threading.current_thread().name))
        if sink.id in fail:
            raise RuntimeError(f"{sink.id} refused")

    dev._write = _record
    return dev


def _active_psu(mgr, writes, fail=()):
    """A PSU injected straight into the manager's active set, onboarded with a uuid."""
    dev = _psu(writes, fail)
    dev.set_uuid(mgr.registry.register(dev.fingerprint, friendly=dev.name))
    mgr._active[dev.instance_id] = dev
    return dev


def _entry(dev, sink_values):
    return {"uuid": dev.uuid, "driver": dev.driver, "hardware_id": "SIM-PSU-0001",
            "friendly": dev.name, "options": {}, "rate_hz": None,
            "sink_values": dict(sink_values)}


def test_restore_does_not_write_sinks(qapp):
    """A saved session with enable=on and 24 V restores the option and the rate onto the
    rediscovered PSU, and writes NOTHING to its sinks."""
    reg = DeviceRegistry()
    src_mgr = DeviceManager([], registry=reg)
    src = _active_psu(src_mgr, [])
    src.write("enable", True)
    src.write("voltage", 24)
    src.set_option("mode", "b")
    src_mgr.set_rate(src.instance_id, 2.0)
    saved = src_mgr.export_active()
    assert saved[0]["sink_values"]["enable"] is True        # the session DOES carry them

    writes: list = []
    mgr = DeviceManager([], registry=reg)                   # a fresh start, same registry
    dev = _psu(writes)
    mgr._merge_found([dev])                                 # discovered, not yet active
    try:
        mgr.request_devices(saved)
        assert _spin(qapp, lambda: not mgr._pending and dev._rate_hz == 2.0)
        _spin(qapp, lambda: False, timeout=0.2)             # nothing deferred either
        assert writes == []
        assert dev._option_values["mode"] == "b"            # options restored
        assert dev._rate_hz == 2.0                          # rate restored
        assert [s for s, *_ in mgr.saved_outputs(dev.instance_id)] == ["voltage", "enable"]
    finally:
        mgr.stop()


def test_saved_outputs_lists_differences_in_safe_order(qapp):
    """Differences only (current_limit already equals its saved value), sinks the device
    no longer declares are dropped, and setpoints come before toggles."""
    writes: list = []
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, writes)
    mgr.request_devices([_entry(dev, {"enable": True, "voltage": 24,
                                      "current_limit": 1.0, "gone": 1})])
    assert mgr.saved_outputs(dev.instance_id) == [
        ("voltage", "Set Voltage", 24, 5.0),
        ("enable", "Enable", True, False),
    ]
    assert writes == []


def test_apply_saved_outputs_off_gui_thread_in_order(qapp):
    writes: list = []
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, writes)
    mgr.request_devices([_entry(dev, {"enable": True, "voltage": 24})])
    results: list = []
    try:
        mgr.apply_saved_outputs(dev.instance_id, on_result=results.append)
        assert _spin(qapp, lambda: results)
        _spin(qapp, lambda: False, timeout=0.1)             # on_result fires only once
        assert [s for s, _v, _t in writes] == ["voltage", "enable"]
        assert all(t != "MainThread" for _s, _v, t in writes)
        assert len(results) == 1
        assert results[0] == [("voltage", True, ""), ("enable", True, "")]
        assert mgr._saved_outputs == {}                     # the applied entry is cleared
        assert mgr.saved_outputs(dev.instance_id) == []
    finally:
        mgr.stop()


def test_apply_saved_outputs_reports_failure(qapp):
    """A failed write is reported per sink, does not stop the later writes, and stays
    pending (so the operator can retry or discard it)."""
    writes: list = []
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, writes, fail={"voltage"})
    mgr.request_devices([_entry(dev, {"enable": True, "voltage": 24})])
    results: list = []
    try:
        mgr.apply_saved_outputs(dev.instance_id, on_result=results.append)
        assert _spin(qapp, lambda: results)
        (res,) = results
        ok = {sid: (good, msg) for sid, good, msg in res}
        assert ok["voltage"][0] is False and "voltage refused" in ok["voltage"][1]
        assert ok["enable"] == (True, "")
        assert [s for s, _v, _t in writes] == ["voltage", "enable"]   # enable still attempted
        assert [s for s, *_ in mgr.saved_outputs(dev.instance_id)] == ["voltage"]
    finally:
        mgr.stop()


def test_project_switch_of_active_device_does_not_write(qapp):
    """A device that is already active (a project switch re-requests it) gets its config
    re-applied at once: still no sink write, and one saved_outputs_pending per request."""
    writes: list = []
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, writes)
    saved = [_entry(dev, {"enable": True, "voltage": 24})]
    pending: list = []
    mgr.saved_outputs_pending.connect(pending.append)
    mgr.request_devices(saved)                              # startup restore
    assert pending == [dev.instance_id]
    pending.clear()
    mgr.request_devices(saved)                              # the project switch
    _spin(qapp, lambda: False, timeout=0.1)
    assert writes == []
    assert pending == [dev.instance_id]


def test_apply_saved_outputs_subset_and_discard(qapp):
    """sink_ids limits the writes to the ones the operator confirmed; discard drops the
    rest without writing."""
    writes: list = []
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, writes)
    mgr.request_devices([_entry(dev, {"enable": True, "voltage": 24})])
    results: list = []
    try:
        mgr.apply_saved_outputs(dev.instance_id, sink_ids=["voltage"],
                                on_result=results.append)
        assert _spin(qapp, lambda: results)
        assert [s for s, _v, _t in writes] == ["voltage"]
        assert [s for s, *_ in mgr.saved_outputs(dev.instance_id)] == ["enable"]
        mgr.discard_saved_outputs(dev.instance_id)
        assert mgr.saved_outputs(dev.instance_id) == []
        assert [s for s, _v, _t in writes] == ["voltage"]
    finally:
        mgr.stop()


def test_restore_sets_options_through_restore_option(qapp):
    """A restore sets each saved option through the device's restore_option (a driver
    whose set writes non-volatile memory overrides it); an operator's set_option does
    not. BaseDevice.restore_option is set_option, so the option still lands."""
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _active_psu(mgr, [])
    calls: list = []
    real = dev.restore_option
    dev.restore_option = lambda key, value: (calls.append((key, value)), real(key, value))
    entry = {**_entry(dev, {}), "options": {"mode": "b"}}
    try:
        mgr.request_devices([entry])
        assert _spin(qapp, lambda: dev._option_values["mode"] == "b")
        assert calls == [("mode", "b")]
        mgr.set_option(dev.instance_id, "mode", "a")          # the operator's change
        assert _spin(qapp, lambda: dev._option_values["mode"] == "a")
        assert calls == [("mode", "b")]
    finally:
        mgr.stop()
