"""DeviceManager device lanes (core.devicelane): every write to one device runs on
ONE thread, in the order issued, with a burst conflated to its last value.

Headless: a session QApplication only, no MainWindow. The device is a BaseDevice with
one SETPOINT sink, injected straight into the manager's active set; its ``_write`` is
replaced by a recorder. The first write blocks on a gate (and the test waits until it
is inside it), so the writes that follow are all pending together.

The per-device lifecycle (DW-3): remove() during a connect, before a connect has
started and while a connect waits for the previous instance; a re-add under the same
instance_id (a new object or the same one); a bounded stop() with a wedged device
call; and no device work after stop(). These use ``_Life``, whose _connect /
_disconnect / _on_option can each be held on a gate.
"""
import threading
import time

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option, Sink, SinkKind, Source, Status
from ferrodac.core.engine import Engine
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


# -- per-device lifecycle (DW-3) -----------------------------------------------------

class _Life(_Dev):
    """Records its lifecycle calls in ``events``: 'connect-done' when _connect returns,
    'disconnect' when _disconnect returns, ('write', value) per _write. _connect,
    _disconnect and the 'slow' option's _on_option each wait on a gate (open by
    default; a test clears it to hold the call) and set an *_entered event first.
    async_config: set_option runs on the device's lane."""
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
    """After stop() nothing runs on a device any more: a write or an async option
    change on a device still listed active comes back cancelled ('device removed'),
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
