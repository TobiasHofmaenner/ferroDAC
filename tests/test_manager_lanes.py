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

The per-device lifecycle (DW-3): remove() during a connect, before a connect has
started and while a connect waits for the previous instance; a re-add under the same
instance_id (a new object or the same one); a bounded stop() with a wedged device
call; and no device work after stop(). These use ``_Life``, whose _connect /
_disconnect / _on_option can each be held on a gate.

Option changes, restore and check (DW-4): set_option, a session-restore apply and
check() run on the device's lane for every driver (async_config is a no-op), a
restore attempts every step and reports its failures once, and a check that raises
reports why.

The sync verbs (DW-6): write_sync and set_option_sync run on the device's lane, in
order with the UI/routed writes (a barrier, never merged); inline when called from
the lane thread itself; a driver error comes back as (False, why); a wait past
SYNC_TIMEOUT_S, or past a remote command's ttl, withdraws the op ('not applied').

A connect that fails on a busy port (the Windows "Access is denied" a discovery probe
or a not-yet-freed handle causes) is retried with a bounded backoff before it is
reported; any other connect failure is reported at once (``_BusyDev``).
"""
import logging
import threading
import time

import pytest
from winserial_fake import access_denied

from ferrodac.core import manager as manager_mod
from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option, Sink, SinkKind, Source, Status
from ferrodac.core.engine import Engine
from ferrodac.core.identity import DeviceRegistry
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


class _Norm(_Dev):
    """A device with one text option, 'host', that it stores lower-cased (as a driver
    shows the value it read back); every set is recorded in ``sets``."""

    def __init__(self):
        BaseDevice.__init__(self, "norm:1", "Norm", Interface(kind="sim"),
                            options=[Option("host", "Host", kind="text", value="a")])
        self.sets: list = []

    def _on_option(self, key, value):
        self.sets.append(value)
        self._option_values[key] = str(value).lower()


def test_config_dialog_text_option_shows_the_device_value_and_skips_unchanged(qapp):
    """The open dialog's text entry follows the device's value after a set (the value
    read back, not what was typed), and an editingFinished with the text the option
    holds already (focus merely left the entry) sets nothing."""
    from ferrodac.ui.app import ConfigDialog
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Norm()
    mgr._active[dev.instance_id] = dev
    dlg = ConfigDialog(mgr, dev.instance_id)
    try:
        edit = dlg._option_edits["host"]
        edit.editingFinished.emit()                  # unchanged "a": nothing to set
        edit.setText("B")
        edit.editingFinished.emit()
        assert _spin(qapp, lambda: edit.text() == "b")
        edit.editingFinished.emit()                  # "b" is the value: nothing again
        _spin(qapp, lambda: False, timeout=0.1)
        assert dev.sets == ["B"]
    finally:
        dlg.close()
        dlg.deleteLater()
        mgr.stop()


def test_async_option_failure_is_reported_and_cleared(qapp):
    """An option change that raises (run on the device lane) is signalled as
    'option <key>' and shown in last_error; a later success of the same key clears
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


# -- per-device lifecycle (DW-3) -----------------------------------------------------

class _Life(_Dev):
    """Records its lifecycle calls in ``events``: 'connect-done' when _connect returns,
    'disconnect' when _disconnect returns, ('write', value) per _write. _connect,
    _disconnect and the 'slow' option's _on_option each wait on a gate (open by
    default; a test clears it to hold the call) and set an *_entered event first.
    set_option runs on the device's lane (as for every device; async_config is a
    no-op kept for compatibility)."""
    async_config = True

    def __init__(self, iid="life:1"):
        super().__init__(iid)
        self._options = [Option(key="slow", name="Slow", kind="text")]
        self._option_values = {"slow": None}
        self.events: list = []
        self.connect_entered, self.connect_gate = threading.Event(), threading.Event()
        self.disconnect_entered, self.disconnect_gate = threading.Event(), threading.Event()
        self.option_entered, self.option_gate = threading.Event(), threading.Event()
        for gate in (self.connect_gate, self.disconnect_gate, self.option_gate):
            gate.set()

    def _connect(self):
        self.connect_entered.set()
        self.connect_gate.wait(10)
        self.events.append("connect-done")

    def _disconnect(self):
        self.disconnect_entered.set()
        self.disconnect_gate.wait(10)
        self.events.append("disconnect")

    def _write(self, sink, value):
        self.events.append(("write", value))

    def _on_option(self, key, value):
        self.option_entered.set()
        self.option_gate.wait(10)


def _poll_threads(iid):
    return [t for t in threading.enumerate() if t.name == f"poll-{iid}" and t.is_alive()]


def _lane_threads(iid):
    return [t for t in threading.enumerate() if t.name == f"devlane-{iid}" and t.is_alive()]


def _record_starts(d) -> list:
    """Record every d.start() call (engine.start_device starts streaming through it)."""
    starts: list = []
    real_start = d.start

    def _start(emit):
        starts.append(emit)
        real_start(emit)
    d.start = _start
    return starts


def test_remove_during_connect_leaves_no_zombie(qapp):
    """remove() while the connect is running: the connect finishes, streaming never
    starts, then the link is closed. No poll thread survives and the engine no
    longer holds the device."""
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    d = _Life()
    starts = _record_starts(d)
    d.connect_gate.clear()
    try:
        mgr.add_user_device(d, user=False)
        assert d.connect_entered.wait(2)
        mgr.remove(d.instance_id)
        d.connect_gate.set()
        assert _spin(qapp, lambda: "disconnect" in d.events and not mgr._retiring)
        assert starts == []                              # streaming never started
        assert d.events == ["connect-done", "disconnect"]
        assert not d._streaming
        assert d._thread is None
        assert d.instance_id not in engine._devices
        assert not _poll_threads(d.instance_id)
        assert d.status == Status.DISCONNECTED
    finally:
        d.connect_gate.set()
        mgr.stop()
        engine.shutdown()


def test_remove_before_connect_starts_cancels_queued_work(qapp):
    """A connect still queued when the device is removed never runs, and neither does
    the work queued behind it (it could not apply to an unconnected device); only the
    disconnect runs, once."""
    mgr = DeviceManager([], engine=None, registry=None)
    d = _Life()
    d.option_gate.clear()
    mgr._active[d.instance_id] = d
    try:
        mgr.set_option(d.instance_id, "slow", "x")      # holds the device's lane
        assert d.option_entered.wait(2)
        mgr._active.pop(d.instance_id)
        mgr.add_user_device(d, user=False)              # connect queued behind it
        mgr.write(d.instance_id, "sp", 1.0)             # write queued behind the connect
        mgr.remove(d.instance_id)
        # pinned at remove time (the connect op's own stop_requested check would
        # otherwise hide it): _retire cancelled the queued connect and everything
        # behind it, so the retired lane now holds only the disconnect
        lane = mgr._retiring[d.instance_id][-1]
        assert [o.kind for o in lane._queue] == ["disconnect"]
        d.option_gate.set()
        assert _spin(qapp, lambda: "disconnect" in d.events and not mgr._retiring)
        _spin(qapp, lambda: False, timeout=0.1)          # nothing else follows
        assert not d.connect_entered.is_set()            # _connect never called
        assert not [e for e in d.events if isinstance(e, tuple)]   # _write never called
        assert d.events.count("disconnect") == 1
    finally:
        d.option_gate.set()
        mgr.stop()


def test_remove_while_waiting_for_previous_instance_cancels_queued_work(qapp):
    """A connect still waiting for the previous instance under its instance_id when its
    device is removed never connects, and the work queued behind it is dropped (it
    could not apply to a device that never connected); only the disconnect runs."""
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    d1, d2 = _Life(), _Life()
    iid = d1.instance_id
    d1.disconnect_gate.clear()
    try:
        mgr.add_user_device(d1, user=False)
        assert _spin(qapp, lambda: d1.status == Status.CONNECTED)
        mgr.remove(iid)
        assert d1.disconnect_entered.wait(2)
        mgr.add_user_device(d2, user=False)              # its connect waits for d1's lane
        lane = mgr._lanes[iid]
        assert _spin(qapp, lambda: lane.thread is not None
                     and not [o for o in list(lane._queue) if o.kind == "connect"])
        mgr.write(iid, "sp", 3.0)                        # queued behind that connect
        mgr.remove(iid)
        d1.disconnect_gate.set()
        assert _spin(qapp, lambda: "disconnect" in d2.events and not mgr._retiring)
        _spin(qapp, lambda: False, timeout=0.1)          # nothing else follows
        assert not d2.connect_entered.is_set()           # _connect never called
        assert not [e for e in d2.events if isinstance(e, tuple)]   # _write never called
        assert d2.events.count("disconnect") == 1
        assert iid not in engine._devices
    finally:
        d1.disconnect_gate.set()
        mgr.stop()
        engine.shutdown()


def test_readd_same_object_after_remove_connects_again(qapp):
    """The same device object, removed and added again, gets a fresh lane: it connects
    and streams again once its previous disconnect is done."""
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    d = _Life()
    iid = d.instance_id
    try:
        mgr.add_user_device(d, user=False)
        assert _spin(qapp, lambda: engine._devices.get(iid) is d and d._streaming)
        mgr.remove(iid)
        mgr.add_user_device(d, user=False)
        assert _spin(qapp, lambda: d.events.count("connect-done") == 2
                     and engine._devices.get(iid) is d and d._streaming)
        assert d.events == ["connect-done", "disconnect", "connect-done"]
        mgr.write(iid, "sp", 2.0)
        assert _spin(qapp, lambda: ("write", 2.0) in d.events)
    finally:
        mgr.stop()
        engine.shutdown()


def test_no_device_work_after_stop(qapp):
    """After stop() nothing runs on a device any more: a write or an option change on
    a device still listed active comes back cancelled ('device removed'),
    as does a later remove()'s disconnect. No new lane thread starts. (closeEvent:
    the engine's final drain routes sink writes after manager.stop().)"""
    mgr = DeviceManager([], engine=None, registry=None)
    d = _Life()
    iid = d.instance_id
    mgr.add_user_device(d, user=False)
    assert _spin(qapp, lambda: d.status == Status.CONNECTED)
    mgr.stop()
    assert d.events == ["connect-done", "disconnect"]
    assert not _lane_threads(iid)
    _spin(qapp, lambda: not mgr._retiring)               # the retired lane is forgotten
    mgr.write(iid, "sp", 5.0)
    mgr.set_option(iid, "slow", "y")
    assert not _lane_threads(iid)
    mgr.remove(iid)
    _spin(qapp, lambda: False, timeout=0.2)
    assert d.events == ["connect-done", "disconnect"]   # no _write, no 2nd _disconnect
    assert not d.option_entered.is_set()
    assert not _lane_threads(iid)


def test_readd_same_iid_waits_for_previous_disconnect(qapp):
    """A new device object under the same instance_id connects only once the removed
    one has released the link; the engine then holds the new one."""
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    d1, d2 = _Life(), _Life()
    iid = d1.instance_id
    d1.disconnect_gate.clear()
    try:
        mgr.add_user_device(d1, user=False)
        assert _spin(qapp, lambda: engine._devices.get(iid) is d1 and d1._streaming)
        mgr.remove(iid)
        assert d1.disconnect_entered.wait(2)
        mgr.add_user_device(d2, user=False)
        _spin(qapp, lambda: False, timeout=0.3)
        assert not d2.connect_entered.is_set()           # still waiting for d1
        assert d2.status != Status.CONNECTED
        d1.disconnect_gate.set()
        assert _spin(qapp, lambda: d2.status == Status.CONNECTED
                     and engine._devices.get(iid) is d2)
        assert d1.events == ["connect-done", "disconnect"]
        assert d2._streaming
        assert _spin(qapp, lambda: not mgr._retiring)
        assert engine._devices[iid] is d2
    finally:
        d1.disconnect_gate.set()
        mgr.stop()
        engine.shutdown()


def test_stop_is_bounded_and_parks_a_wedged_lane(qapp, monkeypatch):
    """stop() disconnects on the device's lane, not the GUI thread: a disconnect that
    hangs costs stop() at most the 2 s join, and its lane thread is parked for the
    exit reaper."""
    from ferrodac.core import manager as manager_mod

    parked: list = []
    monkeypatch.setattr(manager_mod, "_parked", parked)
    mgr = DeviceManager([], engine=None, registry=None)
    d = _Life()
    lane_thread = None
    try:
        mgr.add_user_device(d, user=False)
        assert _spin(qapp, lambda: d.status == Status.CONNECTED)
        lane = mgr._lanes[d.instance_id]
        d.disconnect_gate.clear()                        # _disconnect now hangs (10 s)
        t0 = time.monotonic()
        mgr.stop()
        elapsed = time.monotonic() - t0
        lane_thread = lane.thread
        assert elapsed < 3.5, f"stop() took {elapsed:.1f} s"
        assert d.disconnect_entered.is_set()
        assert lane_thread is not None and lane_thread in parked
    finally:
        d.disconnect_gate.set()
        if lane_thread is not None:
            lane_thread.join(5)


def test_engine_stop_device_keeps_newer_instance(qapp):
    """stop_device on an older object under the same instance_id stops only that
    object: it does not evict (or stop) the newer one the engine now holds."""
    engine = Engine()
    d1, d2 = _Dev("same:1"), _Dev("same:1")
    try:
        engine.start_device(d1)
        engine.start_device(d2)
        engine.stop_device(d1)
        assert engine._devices["same:1"] is d2
        assert d2._streaming
        assert not d1._streaming
    finally:
        engine.shutdown()


# -- option changes, restore and check off the GUI thread (DW-4) --------------------

class _Slow(_Dev):
    """A plain BaseDevice (no async_config) with one text option, 'slow', whose
    _on_option records its thread, sets ``entered`` and waits on ``gate``."""

    def __init__(self):
        BaseDevice.__init__(self, "slow:1", "Slow", Interface(kind="sim"),
                            options=[Option("slow", "Slow", kind="text")])
        self.threads: list = []
        self.entered, self.gate = threading.Event(), threading.Event()

    def _on_option(self, key, value):
        self.threads.append(threading.current_thread())
        self.entered.set()
        self.gate.wait(2)


def test_plain_device_option_runs_off_gui_thread(qapp):
    """Every option change runs on the device's lane, async_config or not: set_option
    returns at once, _on_option runs off the GUI thread, and active_changed plus
    available_changed follow once it has run."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Slow()
    assert not getattr(dev, "async_config", False)
    iid = dev.instance_id
    mgr._active[iid] = dev
    fired: list = []
    mgr.active_changed.connect(lambda: fired.append("active"))
    mgr.available_changed.connect(lambda: fired.append("available"))
    try:
        t0 = time.monotonic()
        mgr.set_option(iid, "slow", "x")
        elapsed = time.monotonic() - t0
        assert elapsed < 0.05, f"set_option blocked the caller for {elapsed:.2f} s"
        assert dev.entered.wait(2)
        assert dev.threads[0] is not threading.main_thread()
        _spin(qapp, lambda: False, timeout=0.1)
        assert fired == []                               # still being applied
        dev.gate.set()
        assert _spin(qapp, lambda: {"active", "available"} <= set(fired))
        assert {o.key: o.value for o in mgr.descriptor(iid).options} == {"slow": "x"}
    finally:
        dev.gate.set()
        mgr.stop()


class _Restore(_Dev):
    """A plain BaseDevice with options 'bad' (its change raises
    RuntimeError('refused')) and 'good' (held on ``gate``), a settable rate and the
    SETPOINT sink 'sp'. Records (key, value, thread) per _on_option and
    (sink, value) per _write."""

    def __init__(self):
        from ferrodac.core.device import RateControl, RateMode
        BaseDevice.__init__(
            self, "rst:1", "Rst", Interface(kind="sim"),
            sources=[Source(id="ch", name="ch")],
            sinks=[Sink(id="sp", name="SP", kind=SinkKind.SETPOINT)],
            options=[Option("bad", "Bad", kind="text"), Option("good", "Good", kind="text")],
            rate=RateControl(RateMode.SETTABLE, default_hz=1.0, min_hz=0.1, max_hz=10.0))
        self.applied: list = []
        self.writes: list = []
        self.gate = threading.Event()

    def _on_option(self, key, value):
        self.applied.append((key, value, threading.current_thread()))
        if key == "bad":
            raise RuntimeError("refused")
        self.gate.wait(2)

    def _write(self, sink, value):
        self.writes.append((sink.id, value))


def test_restore_runs_off_gui_and_isolates_failures(qapp):
    """A session restore resolving onto an active device submits ONE 'restore' op to
    its lane and returns: the entry leaves _pending at once. On the lane a failing
    option does not stop the rest ('good' and the rate still land), and the op is
    reported once as a 'restore' failure naming the option. The saved sink value is
    remembered, never written (resolution A2: restore applies options and rate only).
    Later active_changed emissions do not apply the entry again."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Restore()
    uid = "u-restore"
    dev.set_uuid(uid)
    iid = dev.instance_id
    mgr._active[iid] = dev
    mgr._pending[uid] = {"uuid": uid, "options": {"bad": "b", "good": "g"},
                         "rate_hz": 5.0, "sink_values": {"sp": 3.0}}
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))

    def _good():
        return [a for a in dev.applied if a[0] == "good"]

    try:
        t0 = time.monotonic()
        mgr._try_resolve()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.05, f"_try_resolve blocked the caller for {elapsed:.2f} s"
        assert uid not in mgr._pending
        dev.gate.set()
        assert _spin(qapp, lambda: fired)
        assert len(_good()) == 1
        _key, value, thread = _good()[0]
        assert value == "g" and thread is not threading.main_thread()
        options = {o.key: o.value for o in mgr.descriptor(iid).options}
        assert options == {"bad": None, "good": "g"}     # 'bad' rolled back
        assert mgr.descriptor(iid).rate_hz == 5.0
        assert dev.writes == []                          # sp remembered, not written
        assert mgr.saved_outputs(iid) == [("sp", "SP", 3.0, None)]
        assert len(fired) == 1
        f_iid, what, msg = fired[0]
        assert (f_iid, what) == (iid, "restore")
        assert "option bad" in msg and "refused" in msg

        for _ in range(3):
            mgr.active_changed.emit()
        _spin(qapp, lambda: False, timeout=0.2)
        assert len(_good()) == 1                         # applied once, no retry loop
        assert len(fired) == 1
    finally:
        dev.gate.set()
        mgr.stop()


def test_check_reports_exception_text(qapp):
    """A check() that raises reaches on_result as CheckResult(False, 'Check failed:
    <why>'), not a bare 'Check failed.'."""
    from ferrodac.core.device import CheckResult
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev("chk:1")

    def _check():
        raise RuntimeError("no route")
    dev.check = _check
    mgr._active[dev.instance_id] = dev
    got: list = []
    try:
        mgr.check(dev.instance_id, got.append)
        assert _spin(qapp, lambda: got)
        assert got == [CheckResult(False, "Check failed: no route")]
    finally:
        mgr.stop()


# -- sync verbs on the device lane (DW-6) --------------------------------------------

def _lane_holds_sync(mgr, iid) -> bool:
    """True once a sync op (write_sync / set_option_sync) sits in the device's queue."""
    lane = mgr._lanes.get(iid)
    return lane is not None and any(o.sync for o in list(lane._queue))


class _Two(BaseDevice):
    driver = "lanetest"

    def __init__(self, iid="two:1"):
        super().__init__(iid, "Two", Interface(kind="sim"),
                         sources=[Source(id="ch", name="ch")],
                         sinks=[Sink(id="a", name="A", kind=SinkKind.SETPOINT),
                                Sink(id="b", name="B", kind=SinkKind.SETPOINT)])

    def _read(self, src):
        return 1.0, 0


def test_write_sync_is_ordered_with_async_writes(qapp):
    """A write_sync (hub agent / control surface) queues on the device's lane behind the
    local writes issued before it, and the ones issued after it queue behind it. It is
    never merged and no write merges across it, so every value reaches the hardware,
    in order."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    log, entered, gate = _gated(dev)
    mgr._active[iid] = dev
    out: list = []
    t = threading.Thread(target=lambda: out.append(mgr.write_sync(iid, "sp", 2.0)))
    try:
        mgr.write(iid, "sp", 0.0)                        # the gated one
        assert entered.wait(2)
        mgr.write(iid, "sp", 1.0)
        t.start()
        _spin(qapp, lambda: _lane_holds_sync(mgr, iid), timeout=1.0)
        mgr.write(iid, "sp", 3.0)
        gate.set()
        t.join(5)
        assert out == [(True, "")]
        _spin(qapp, lambda: len(log) >= 4 and _sp(dev) == 3.0, timeout=2.0)
        assert log == [0.0, 1.0, 2.0, 3.0]
        assert _sp(dev) == 3.0
    finally:
        gate.set()
        t.join(5)
        mgr.stop()


def test_write_sync_reentrant_from_lane_thread(qapp, monkeypatch):
    """A driver that issues write_sync from inside its own write (on the device's lane
    thread) runs it inline instead of queueing behind itself: no deadlock."""
    from ferrodac.core import manager as manager_mod
    # bounds a regression (a self-deadlock would otherwise wait the full 60 s)
    monkeypatch.setattr(manager_mod, "SYNC_TIMEOUT_S", 2.0, raising=False)
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Two()
    iid = dev.instance_id
    written: list = []
    inner: list = []

    def _write(sink, value):
        written.append((sink.id, value))
        if sink.id == "a":
            inner.append(mgr.write_sync(iid, "b", 1.0))
    dev._write = _write
    mgr._active[iid] = dev
    out: list = []
    t = threading.Thread(target=lambda: out.append(mgr.write_sync(iid, "a", 5.0)))
    try:
        t0 = time.monotonic()
        t.start()
        t.join(5)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"write_sync took {elapsed:.1f} s"
        assert out == [(True, "")]
        assert inner == [(True, "")]
        assert written == [("a", 5.0), ("b", 1.0)]
        values = {s.id: s.value for s in dev.describe().sinks}
        assert values == {"a": 5.0, "b": 1.0}
    finally:
        t.join(5)
        mgr.stop()


def test_write_sync_reports_driver_error(qapp):
    """A driver error comes back as (False, its message), is noted on the descriptor
    and is reported once on the GUI thread (device_op_failed). Called here from the
    GUI thread itself: run_sync waits on a threading.Event, not on the Qt loop."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    _failing(dev, "out of range")
    mgr._active[iid] = dev
    fired: list = []
    mgr.device_op_failed.connect(lambda *a: fired.append(a))
    try:
        assert mgr.write_sync(iid, "sp", 1.0) == (False, "out of range")
        assert "out of range" in (mgr.descriptor(iid).last_error or "")
        assert _spin(qapp, lambda: fired)
        _spin(qapp, lambda: False, timeout=0.1)
        assert fired == [(iid, "write sp", "out of range")]
    finally:
        mgr.stop()


def test_write_sync_timeout_cancels_queued_op(qapp, monkeypatch):
    """A write_sync still queued after SYNC_TIMEOUT_S is withdrawn: it returns
    (False, '... not applied') and its value never reaches the device, even once the
    device is free again."""
    from ferrodac.core import manager as manager_mod
    monkeypatch.setattr(manager_mod, "SYNC_TIMEOUT_S", 0.2)
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    log, entered, gate = _gated(dev)
    mgr._active[iid] = dev
    try:
        mgr.write(iid, "sp", 0.0)                        # holds the lane
        assert entered.wait(2)
        t0 = time.monotonic()
        ok, why = mgr.write_sync(iid, "sp", 7.0)
        elapsed = time.monotonic() - t0
        assert not ok
        assert why == "timed out after 0.2s waiting for the device — not applied"
        assert elapsed < 2.0
        gate.set()
        _spin(qapp, lambda: False, timeout=0.3)
        assert log == [0.0]
        assert _sp(dev) == 0.0
    finally:
        gate.set()
        mgr.stop()


class _Opt(_Dev):
    """A _Dev with one text option, 'mode'."""

    def __init__(self):
        BaseDevice.__init__(self, "opt:1", "Opt", Interface(kind="sim"),
                            sources=[Source(id="ch", name="ch")],
                            sinks=[Sink(id="sp", name="SP", kind=SinkKind.SETPOINT)],
                            options=[Option("mode", "Mode", kind="text")])


def test_set_option_sync_runs_on_lane_after_pending_write(qapp):
    """set_option_sync on an active device runs on its lane, after the writes already
    queued there, and the new value is in place when it returns."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Opt()
    iid = dev.instance_id
    order: list = []
    entered, gate = threading.Event(), threading.Event()

    def _write(sink, value):
        order.append(("write", value))
        if len(order) == 1:
            entered.set()
            gate.wait(5)
    dev._write = _write
    dev._on_option = lambda key, value: order.append(("option", key, value))
    mgr._active[iid] = dev
    out: list = []

    def _call():
        out.append(mgr.set_option_sync(iid, "mode", "fast"))
        opt = next(o for o in mgr.descriptor(iid).options if o.key == "mode")
        out.append(opt.value)

    t = threading.Thread(target=_call)
    try:
        mgr.write(iid, "sp", 0.0)                        # the gated one
        assert entered.wait(2)
        mgr.write(iid, "sp", 1.0)                        # pending behind it
        t.start()
        _spin(qapp, lambda: _lane_holds_sync(mgr, iid), timeout=1.0)
        gate.set()
        t.join(5)
        assert out == [(True, ""), "fast"]
        assert order == [("write", 0.0), ("write", 1.0), ("option", "mode", "fast")]
    finally:
        gate.set()
        t.join(5)
        mgr.stop()


def test_an_option_that_redeclares_an_accuracy_reports_it(qapp):
    """The charts' uncertainty bands are read again only on provenance_changed. A
    write that changes a σ model emitted it, an option that does (the sensor type of an
    SDL200) did not, so the bands kept the old accuracy."""
    from ferrodac.core.uncertainty import Abs
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Opt()
    changed: list = []
    mgr.provenance_changed.connect(lambda: changed.append(1))
    dev._on_option = lambda key, value: dev.set_uncertainty("ch", Abs(0.5))
    mgr._active[dev.instance_id] = dev
    try:
        mgr.set_option(dev.instance_id, "mode", "fast")
        assert _spin(qapp, lambda: changed == [1])
        mgr.set_option(dev.instance_id, "mode", "fast")      # the same model: nothing new
        _spin(qapp, lambda: False, timeout=0.2)
        assert changed == [1]
    finally:
        mgr.stop()


def test_a_restore_that_redeclares_an_accuracy_reports_it(qapp):
    """Opening a project applies its saved options as one 'restore' op. When one of them
    changed an accuracy nothing said so, and the change stayed flagged until some later,
    unrelated write or option change announced it."""
    from ferrodac.core.uncertainty import Abs
    mgr = DeviceManager([], engine=None, registry=DeviceRegistry())
    dev = _Opt()
    changed: list = []
    mgr.provenance_changed.connect(lambda: changed.append(1))
    dev._on_option = lambda key, value: dev.set_uncertainty("ch", Abs(float(value)))
    dev.set_uuid(mgr.registry.register(dev.fingerprint, friendly=dev.name))
    mgr._active[dev.instance_id] = dev
    try:
        (entry,) = mgr.export_active()
        entry["options"] = {"mode": "0.5"}
        mgr.request_devices([entry])
        assert _spin(qapp, lambda: dev._option_values["mode"] == "0.5")
        assert _spin(qapp, lambda: changed == [1])
        mgr.request_devices([entry])                         # the same model: nothing new
        _spin(qapp, lambda: False, timeout=0.2)
        assert changed == [1] and dev.take_provenance_dirty() is False
    finally:
        mgr.stop()


def test_write_sync_ttl_bounds_the_wait_and_never_applies_late(qapp):
    """A remote command's TTL travels into the lane: a write_sync still queued when its
    ttl runs out returns (False, 'expired, not applied') at once, well inside
    SYNC_TIMEOUT_S, and is never applied once the device is free."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Dev()
    iid = dev.instance_id
    log, entered, gate = _gated(dev)
    mgr._active[iid] = dev
    try:
        mgr.write(iid, "sp", 0.0)                        # holds the lane
        assert entered.wait(2)
        t0 = time.monotonic()
        result = mgr.write_sync(iid, "sp", 7.0, ttl=0.2)
        elapsed = time.monotonic() - t0
        assert result == (False, "expired, not applied")
        assert elapsed < 2.0
        gate.set()
        _spin(qapp, lambda: False, timeout=0.3)
        assert log == [0.0]
        # a ttl that has not run out changes nothing
        assert mgr.write_sync(iid, "sp", 8.0, ttl=5.0) == (True, "")
        assert log == [0.0, 8.0]
    finally:
        gate.set()
        mgr.stop()


# -- a connect on a busy port is retried (the Windows "Access is denied") ------------ #

class _BusyDev(_Dev):
    """_connect fails ``busy`` times with ``error`` (default: pyserial's Windows "Access
    is denied"), then succeeds. ``calls`` counts the tries."""

    def __init__(self, busy, error=None):
        super().__init__("busy:COM9")
        self.busy = busy
        self.error = error
        self.calls = 0

    def _connect(self):
        self.calls += 1
        if self.calls <= self.busy:
            raise self.error if self.error is not None else access_denied("COM9")


@pytest.fixture
def fast_retry(monkeypatch):
    """CONNECT_BUSY_RETRY_S cut to 10 ms steps (same count: six retries)."""
    monkeypatch.setattr(manager_mod, "CONNECT_BUSY_RETRY_S", (0.01,) * 6)


def _failures(mgr) -> list:
    got: list = []
    mgr.device_op_failed.connect(lambda iid, what, err: got.append((iid, what, err)))
    return got


def test_a_busy_port_is_retried_until_the_connect_succeeds(qapp, fast_retry, caplog):
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    failed = _failures(mgr)
    d = _BusyDev(busy=2)
    try:
        with caplog.at_level(logging.INFO, logger="manager"):
            mgr.add_user_device(d, user=False)
            assert _spin(qapp, lambda: d.status == Status.CONNECTED and d._streaming)
            _spin(qapp, lambda: False, timeout=0.1)
        assert d.calls == 3 and failed == []
        assert d.describe().last_error is None
        retries = [r.getMessage() for r in caplog.records if "port busy" in r.getMessage()]
        assert len(retries) == 2
        assert retries[0].startswith("busy:COM9: port busy, retry 1/6 in 0.01 s (")
        assert "Access is denied" in retries[0] and "retry 2/6" in retries[1]
        assert all(r.levelno == logging.INFO for r in caplog.records
                   if "port busy" in r.getMessage())
    finally:
        mgr.stop()
        engine.shutdown()


def test_a_port_that_stays_busy_fails_once_after_the_whole_budget(qapp, fast_retry, caplog):
    mgr = DeviceManager([], engine=None, registry=None)
    failed = _failures(mgr)
    d = _BusyDev(busy=99)
    try:
        with caplog.at_level(logging.INFO, logger="manager"):
            mgr.add_user_device(d, user=False)
            assert _spin(qapp, lambda: failed)
            _spin(qapp, lambda: False, timeout=0.1)
        assert d.calls == 7                               # the first try + six retries
        assert len(failed) == 1 and failed[0][:2] == ("busy:COM9", "connect")
        assert "Access is denied" in failed[0][2]
        assert d.status == Status.ERROR and "Access is denied" in d.describe().last_error
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert [r.getMessage()[:28] for r in warnings] == ["busy:COM9: connect failed: c"]
        assert mgr.is_active(d.instance_id)               # still listed: add / remove
    finally:
        mgr.stop()


def test_any_other_connect_failure_is_reported_at_once(qapp, fast_retry, caplog):
    mgr = DeviceManager([], engine=None, registry=None)
    failed = _failures(mgr)
    d = _BusyDev(busy=99, error=RuntimeError("not an LSC on this port"))
    try:
        with caplog.at_level(logging.INFO, logger="manager"):
            mgr.add_user_device(d, user=False)
            assert _spin(qapp, lambda: failed)
            _spin(qapp, lambda: False, timeout=0.1)
        assert d.calls == 1
        assert failed == [("busy:COM9", "connect", "not an LSC on this port")]
        assert not [r for r in caplog.records if "port busy" in r.getMessage()]
    finally:
        mgr.stop()


def test_a_remove_during_the_backoff_stops_the_retries(qapp, monkeypatch):
    monkeypatch.setattr(manager_mod, "CONNECT_BUSY_RETRY_S", (0.01, 30.0, 30.0, 30.0, 30.0, 30.0))
    mgr = DeviceManager([], engine=None, registry=None)
    failed = _failures(mgr)
    d = _BusyDev(busy=99)
    disconnected = threading.Event()
    real_disconnect = d._disconnect
    d._disconnect = lambda: (real_disconnect(), disconnected.set())
    try:
        mgr.add_user_device(d, user=False)
        assert _spin(qapp, lambda: d.calls == 2)          # inside the 30 s backoff
        assert d.status == Status.CONNECTING              # shown connecting, not failed
        t0 = time.monotonic()
        mgr.remove(d.instance_id)
        assert disconnected.wait(2)
        assert time.monotonic() - t0 < 1.0                # the backoff ended at once
        assert _spin(qapp, lambda: not mgr._retiring)
        _spin(qapp, lambda: False, timeout=0.1)
        assert d.calls == 2 and failed == []              # no more tries, nothing reported
        assert d.status == Status.DISCONNECTED
    finally:
        mgr.stop()
