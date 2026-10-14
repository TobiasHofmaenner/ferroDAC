"""DeviceManager device lanes (core.devicelane): every write to one device runs on
ONE thread, in the order issued, with a burst conflated to its last value.

Headless: a session QApplication only, no MainWindow. The device is a BaseDevice with
one SETPOINT sink, injected straight into the manager's active set; its ``_write`` is
replaced by a recorder. The first write blocks on a gate (and the test waits until it
is inside it), so the writes that follow are all pending together.

The failure-surfacing tests (DW-2) make ``_write`` (or an option's ``_on_option``) raise:
a failed op is logged by the 'manager' logger, signalled once per throttle window
(device_op_failed) and folded into the device descriptor's last_error until the same
sink's (or option's) next success, whichever path made it: a UI write, a saved-output
restore or a *_sync verb.
"""
import logging
import threading
import time

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option, Sink, SinkKind, Source
from ferrodac.core.manager import DeviceManager


class _Dev(BaseDevice):
    driver = "lanetest"

    def __init__(self, iid="lane:1"):
        super().__init__(iid, "Lane", Interface(kind="sim"),
                         sources=[Source(id="ch", name="ch")],
                         sinks=[Sink(id="sp", name="SP", kind=SinkKind.SETPOINT)])

    def _read(self, src):
        return 1.0, 0


def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def _gated(dev):
    """Make dev._write record every value; the FIRST call blocks until ``gate`` is
    set. Returns (log, entered, gate)."""
    log: list = []
    entered, gate = threading.Event(), threading.Event()

    def _write(sink, value):
        log.append(value)
        if len(log) == 1:
            entered.set()
            gate.wait(5)
    dev._write = _write
    return log, entered, gate


def _sp(dev):
    return next(s.value for s in dev.describe().sinks if s.id == "sp")


def test_writes_to_one_device_share_one_thread(qapp):
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    idents: list = []

    def _write(sink, value):
        idents.append(threading.get_ident())
        time.sleep(0.002)                     # long enough for writes to overlap
    dev._write = _write
    mgr._active[dev.instance_id] = dev
    try:
        baseline = threading.active_count()
        peak = baseline
        for i in range(50):
            mgr.write(dev.instance_id, "sp", float(i))
            peak = max(peak, threading.active_count())

        def finished():
            nonlocal peak
            peak = max(peak, threading.active_count())
            return _sp(dev) == 49.0
        assert _spin(qapp, finished)
        assert len(set(idents)) == 1, f"writes ran on {len(set(idents))} threads"
        assert peak <= baseline + 1
    finally:
        mgr.stop()


def test_burst_ends_at_last_commanded_value(qapp):
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    log, entered, gate = _gated(dev)
    mgr._active[dev.instance_id] = dev
    try:
        mgr.write(dev.instance_id, "sp", 0.0)
        assert entered.wait(2)
        for i in range(1, 200):
            mgr.write(dev.instance_id, "sp", float(i))
        gate.set()
        assert _spin(qapp, lambda: len(log) >= 2 and _sp(dev) == 199.0)
        _spin(qapp, lambda: False, timeout=0.1)          # nothing else follows
        assert log == [0.0, 199.0]
        assert _sp(dev) == 199.0
    finally:
        gate.set()
        mgr.stop()


def test_non_silent_write_refreshes_once_per_completion(qapp):
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    log, entered, gate = _gated(dev)
    mgr._active[dev.instance_id] = dev
    fired: list = []
    mgr.active_changed.connect(lambda: fired.append(1))
    try:
        mgr.write(dev.instance_id, "sp", 0.0, silent=True)   # the gated one
        assert entered.wait(2)
        for i in range(1, 11):
            mgr.write(dev.instance_id, "sp", float(i))       # merge into one op
        gate.set()
        assert _spin(qapp, lambda: len(log) >= 2 and fired)
        _spin(qapp, lambda: False, timeout=0.2)
        assert log == [0.0, 10.0]
        assert len(fired) == 1
    finally:
        gate.set()
        mgr.stop()


def test_duck_typed_device_write_without_sink_schema(qapp):
    """A device without sink_schema (or take_provenance_dirty) still gets its writes,
    in order and never merged."""
    got: list = []

    class _Duck:
        instance_id = "duck:1"

        def write(self, sink_id, value=None):
            got.append((sink_id, value))

    mgr = DeviceManager([], engine=None, registry=None)
    mgr._active["duck:1"] = _Duck()
    try:
        for v in (1, 2, 3):
            mgr.write("duck:1", "x", v)
        assert _spin(qapp, lambda: len(got) == 3)
        assert got == [("x", 1), ("x", 2), ("x", 3)]
    finally:
        mgr.stop()


def test_new_device_object_gets_a_new_lane_and_the_old_one_retires(qapp):
    """A lane is reused only for the very same device object. A new object under the
    same instance_id (rediscovered, re-minted) gets its own lane; the old one is
    closed, drains, and is dropped from _retiring once it reports closed."""
    mgr = DeviceManager([], engine=None, registry=None)
    old_dev, new_dev = _Dev(), _Dev()
    try:
        old_lane = mgr._lane_for(old_dev)
        assert mgr._lane_for(old_dev) is old_lane
        new_lane = mgr._lane_for(new_dev)
        assert new_lane is not old_lane and new_lane.device is new_dev
        assert old_lane.closed_event.is_set()            # idle: closed at once
        assert _spin(qapp, lambda: old_dev.instance_id not in mgr._retiring)
        assert mgr._lanes[new_dev.instance_id] is new_lane
    finally:
        mgr.stop()


def test_reaper_joins_a_parked_lane_thread(monkeypatch):
    """_park_thread / _reap_parked take a lane's threading.Thread too: one that ends
    within the budget is simply joined; one that does not forces exit code 3."""
    import logging
    import os

    from ferrodac.core import manager as manager_mod

    class _Exited(Exception):
        pass

    def _fake_exit(code):
        raise _Exited(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)
    monkeypatch.setattr(logging, "shutdown", lambda: None)
    monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", 2.0)

    quick = threading.Thread(target=time.sleep, args=(0.1,), daemon=True)
    quick.start()
    monkeypatch.setattr(manager_mod, "_parked", [])
    manager_mod._park_thread(quick)
    manager_mod._reap_parked()                           # joined: no forced exit
    assert not quick.is_alive()

    release = threading.Event()
    stuck = threading.Thread(target=release.wait, args=(10,), daemon=True)
    stuck.start()
    monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(manager_mod, "_parked", [])
    manager_mod._park_thread(stuck)
    try:
        try:
            manager_mod._reap_parked()
        except _Exited as exc:
            assert exc.args == (3,)
        else:
            raise AssertionError("a stuck lane thread did not force the exit")
    finally:
        release.set()


# -- failure surfacing (DW-2) -------------------------------------------------------
def _failing(dev, msg="current 1 A out of range"):
    """Make dev._write raise ValueError(msg) while ``fail[0]`` is true. Returns fail."""
    fail = [True]

    def _write(sink, value):
        if fail[0]:
            raise ValueError(msg)
    dev._write = _write
    return fail


def test_write_failure_is_logged_signalled_and_on_descriptor(qapp, caplog):
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    fail = _failing(dev)
    mgr._active[iid] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    try:
        with caplog.at_level(logging.WARNING, logger="manager"):
            mgr.write(iid, "sp", 1.0)
            assert _spin(qapp, lambda: fired)
            _spin(qapp, lambda: False, timeout=0.1)
        assert fired == [(iid, "write sp", "current 1 A out of range")]
        warned = [r for r in caplog.records
                  if r.name == "manager" and r.levelno == logging.WARNING]
        assert warned and "current 1 A out of range" in warned[0].getMessage()
        assert "out of range" in (mgr.descriptor(iid).last_error or "")
        assert _sp(dev) is None                      # the failed value was not cached

        fail[0] = False
        refreshed: list = []
        mgr.active_changed.connect(lambda: refreshed.append(1))
        mgr.write(iid, "sp", 2.0)
        assert _spin(qapp, lambda: _sp(dev) == 2.0 and refreshed)
        assert mgr.descriptor(iid).last_error is None
        assert len(fired) == 1
    finally:
        mgr.stop()


def test_repeated_failures_are_throttled(qapp, caplog, monkeypatch):
    """A duck-typed device (no sink_schema: merge 'none', so every write runs) failing
    30 times in a burst gives ONE signal; the next failure after the window is
    signalled again and its log line counts the repeats it suppressed."""
    from ferrodac.core import manager as manager_mod
    window = 0.2
    monkeypatch.setattr(manager_mod, "FAIL_REPEAT_S", window)
    calls: list = []

    class _Duck:
        instance_id = "duck:fail"

        def write(self, sink_id, value=None):
            calls.append(value)
            raise RuntimeError("no link")

    mgr = DeviceManager([], engine=None, registry=None)
    mgr._active["duck:fail"] = _Duck()
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    try:
        with caplog.at_level(logging.WARNING, logger="manager"):
            for i in range(30):
                mgr.write("duck:fail", "x", i)
            # all 30 run before the GUI thread handles any result, so the 30
            # reports land well inside one throttle window
            deadline = time.monotonic() + 5
            while len(calls) < 30 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert len(calls) == 30
            time.sleep(0.02)
            assert _spin(qapp, lambda: fired)
            _spin(qapp, lambda: False, timeout=0.05)
            assert fired == [("duck:fail", "write x", "no link")]
            assert not any("suppressed" in r.getMessage() for r in caplog.records)

            time.sleep(window + 0.05)                # the window has passed
            mgr.write("duck:fail", "x", 99)
            assert _spin(qapp, lambda: len(fired) == 2)
        msgs = [r.getMessage() for r in caplog.records if r.name == "manager"]
        assert any("+29 repeats suppressed" in m for m in msgs), msgs
    finally:
        mgr.stop()


def test_config_dialog_shows_last_error(qapp):
    from ferrodac.ui.app import ConfigDialog
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    _failing(dev)
    mgr._active[iid] = dev
    dlg = ConfigDialog(mgr, iid)
    try:
        assert "⚠" not in dlg._info.text()
        mgr.write(iid, "sp", 1.0)
        assert _spin(qapp, lambda: mgr.descriptor(iid).last_error)
        dlg._refresh()
        assert "⚠" in dlg._info.text()
        assert "out of range" in dlg._info.text()
    finally:
        dlg.close()
        dlg.deleteLater()
        mgr.stop()


def test_op_error_summary_names_the_newest_and_counts_the_rest():
    """BaseDevice.note_op_error: the summary names the newest failure (a sink by its
    name, an option by its key) plus how many more there are; None clears an entry;
    a transport error wins; connect() clears every op error."""
    dev = _Dev()
    assert dev.describe().last_error is None
    dev.note_op_error("sink:sp", "too high")
    assert dev.describe().last_error == "SP write failed: too high"
    dev.note_op_error("option:mode", "no such mode")
    assert dev.describe().last_error == "option mode failed: no such mode (+1 more)"
    dev.note_op_error("sink:sp", "still too high")             # now the newest
    assert dev.describe().last_error == "SP write failed: still too high (+1 more)"
    dev.note_op_error("sink:sp", None)
    assert dev.describe().last_error == "option mode failed: no such mode"
    dev._last_error = "port gone"                              # transport error wins
    assert dev.describe().last_error == "port gone"
    dev.connect()                                              # clears both
    assert dev.describe().last_error is None
    dev.note_op_error("sink:sp", "x")
    dev.mark_connecting()
    assert dev.describe().last_error is None


class _Cfg(_Dev):
    """An async_config device with one text option, 'host', whose change raises
    RuntimeError('host unreachable') while ``refuse`` is true."""
    async_config = True

    def __init__(self):
        BaseDevice.__init__(self, "cfg:1", "Cfg", Interface(kind="sim"),
                            options=[Option("host", "Host", kind="text")])
        self.refuse = True

    def _on_option(self, key, value):
        if self.refuse:
            raise RuntimeError("host unreachable")


def test_async_option_failure_is_reported_and_cleared(qapp):
    """An async_config option change that raises (run on the device lane) is signalled
    as 'option <key>' and shown in last_error; a later success of the same key clears
    it."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Cfg()
    mgr._active[dev.instance_id] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    try:
        mgr.set_option(dev.instance_id, "host", "a")
        assert _spin(qapp, lambda: fired)
        assert fired == [("cfg:1", "option host", "host unreachable")]
        assert mgr.descriptor("cfg:1").last_error == "option host failed: host unreachable"
        dev.refuse = False
        refreshed: list = []
        mgr.available_changed.connect(lambda: refreshed.append(1))
        mgr.set_option(dev.instance_id, "host", "b")
        assert _spin(qapp, lambda: refreshed)
        assert mgr.descriptor("cfg:1").last_error is None
    finally:
        mgr.stop()


def test_remote_write_failure_is_shown_locally(qapp):
    """write_sync (the hub's remote command / API path) still returns (False, why), and
    the failure is also on the descriptor and reported on the GUI thread, like a UI
    write; its next success clears it."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    fail = _failing(dev)
    mgr._active[iid] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    out: list = []
    try:
        t = threading.Thread(target=lambda: out.append(mgr.write_sync(iid, "sp", 1.0)))
        t.start()
        t.join(5)
        assert out == [(False, "current 1 A out of range")]
        assert "out of range" in (mgr.descriptor(iid).last_error or "")
        assert _spin(qapp, lambda: fired)
        assert fired == [(iid, "write sp", "current 1 A out of range")]
        fail[0] = False
        assert mgr.write_sync(iid, "sp", 2.0) == (True, "")
        assert mgr.descriptor(iid).last_error is None
    finally:
        mgr.stop()


def test_remote_option_failure_is_shown_locally(qapp):
    """set_option_sync (the hub's remote config / API path) returns (False, why) for an
    option change that raises, notes it on the descriptor and reports it on the GUI
    thread once; its next success returns (True, ''), clears the note and refreshes
    the views (active/available_changed, marshalled home). The test drains those
    queued signals before the manager stops, so none is left for a later test."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Cfg()
    iid = dev.instance_id
    mgr._active[iid] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))

    def _off_gui(value):
        out: list = []
        t = threading.Thread(
            target=lambda: out.append(mgr.set_option_sync(iid, "host", value)))
        t.start()
        t.join(5)
        return out

    try:
        assert _off_gui("a") == [(False, "host unreachable")]
        assert mgr.descriptor(iid).last_error == "option host failed: host unreachable"
        _spin(qapp, lambda: False, timeout=0.2)
        assert fired == [(iid, "option host", "host unreachable")]

        dev.refuse = False
        refreshed: list = []
        mgr.active_changed.connect(lambda: refreshed.append("active"))
        mgr.available_changed.connect(lambda: refreshed.append("available"))
        assert _off_gui("b") == [(True, "")]
        assert mgr.descriptor(iid).last_error is None
        assert _spin(qapp, lambda: {"active", "available"} <= set(refreshed))
        assert len(fired) == 1
    finally:
        mgr.stop()


def test_saved_output_write_clears_the_sink_error(qapp):
    """apply_saved_outputs writes like a UI write as far as last_error goes: a saved
    value that lands clears the failure an earlier write to that sink left."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    fail = _failing(dev)
    mgr._active[iid] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    try:
        mgr.write(iid, "sp", 1.0)
        assert _spin(qapp, lambda: fired)
        assert "out of range" in (mgr.descriptor(iid).last_error or "")

        fail[0] = False
        mgr._saved_outputs[mgr._saved_key(dev, iid)] = {"sp": 2.0}
        results: list = []
        mgr.apply_saved_outputs(iid, on_result=results.append)
        assert _spin(qapp, lambda: results)
        assert results == [[("sp", True, "")]]
        assert mgr.descriptor(iid).last_error is None
    finally:
        mgr.stop()
