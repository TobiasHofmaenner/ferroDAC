"""DeviceManager device lanes (core.devicelane): every write to one device runs on
ONE thread, in the order issued, with a burst conflated to its last value.

Headless: a session QApplication only, no MainWindow. The device is a BaseDevice with
one SETPOINT sink, injected straight into the manager's active set; its ``_write`` is
replaced by a recorder. The first write blocks on a gate (and the test waits until it
is inside it), so the writes that follow are all pending together.
"""
import threading
import time

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Sink, SinkKind, Source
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
