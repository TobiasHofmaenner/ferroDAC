"""Discovery latency (roadmap v1 item 6): the pass publishes after every driver, one
serial-port enumeration serves the whole pass, Bluetooth ports are left out.

Without the QThread: ``_discovery_pass`` is the worker's loop body; the
drivers here are stand-ins whose discover() records calls and can take fake time.
"""

import logging
import threading
from types import SimpleNamespace

import pytest

from ferrodac.core import serial_arbiter
from ferrodac.core.manager import _SLOW_DISCOVER_S, DeviceManager, _discovery_pass
from ferrodac.core.serial_arbiter import discovery_ports, port_scan


def _dev(iid):
    return SimpleNamespace(instance_id=iid)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _driver(name, devices, *, cost=0.0, clock=None, fail=False):
    """A driver class stand-in: discover() returns `devices` (a list, mutable by the
    test between passes), advancing `clock` by `cost`, or raises when `fail`."""
    calls = []

    class Drv:
        @classmethod
        def discover(cls):
            calls.append(name)
            if clock is not None:
                clock.t += cost
            if fail:
                raise RuntimeError(f"{name} broke")
            return list(devices)

    Drv.__name__ = name          # a class-body assignment would not reach type.__name__
    Drv.calls = calls
    return Drv


def _run(drivers, previous=None, stop=None, clock=None):
    emitted, failed = [], []
    results = _discovery_pass(drivers, previous or {}, stop or threading.Event(),
                              lambda found: emitted.append([d.instance_id for d in found]),
                              lambda drv: failed.append(drv.__name__),
                              clock=clock or _Clock())
    return results, emitted, failed


# -- the pass ------------------------------------------------------------------------ #

def test_pass_publishes_after_each_driver_and_once_more_at_the_end():
    sims = _driver("sims", [_dev("sim:1"), _dev("sim:2")])
    slow = _driver("tpg", [_dev("tpg:COM3")])
    _, emitted, _ = _run([sims, slow])
    assert emitted == [["sim:1", "sim:2"],                      # the sims, at once
                       ["sim:1", "sim:2", "tpg:COM3"]]          # then the serial find


def test_previous_pass_devices_stay_listed_while_their_driver_is_still_probing():
    sims = _driver("sims", [_dev("sim:1")])
    slow = _driver("tpg", [_dev("tpg:COM3")])
    previous, _, _ = _run([sims, slow])
    _, emitted, _ = _run([sims, slow], previous)
    # the first emit of pass 2 (after the sims) still carries the TPG from pass 1
    assert emitted[0] == ["sim:1", "tpg:COM3"]


def test_a_removed_device_is_available_again_before_the_pass_is_over(qapp):
    """Nothing changed in what the drivers find, yet the list is published after each: a
    device removed during a pass (its Add had failed, the instrument was off) came back
    with the pass's last list only, 28 s later when the others then looked at its port."""
    seen = []

    class _Step:
        def __init__(self, do):
            self.do = do

        def discover(self):
            seen.append("k:1" in mgr._available)
            return self.do() or []

    dev = _dev("k:1")
    mgr = DeviceManager([], engine=None, registry=None)
    mgr._active["k:1"] = dev
    try:
        _discovery_pass([_Step(lambda: [dev]), _Step(lambda: mgr._active.clear()),
                         _Step(lambda: None)], {}, threading.Event(), mgr._merge_found,
                        lambda drv: pytest.fail("discover() raised"))
        assert seen == [False, False, True]        # the third driver may take its time
    finally:
        mgr.stop()


def test_a_vanished_device_drops_out_once_its_driver_has_rescanned():
    devices = [_dev("tpg:COM3")]
    sims = _driver("sims", [_dev("sim:1")])
    tpg = _driver("tpg", devices)
    previous, _, _ = _run([sims, tpg])
    devices.clear()                                            # unplugged
    _, emitted, _ = _run([sims, tpg], previous)
    assert emitted[0] == ["sim:1", "tpg:COM3"]                 # not yet rescanned
    assert emitted[-1] == ["sim:1"]                            # gone after its driver ran


def test_a_failing_driver_keeps_its_previous_devices_and_is_reported():
    good = _driver("good", [_dev("g:1")])
    bad_ok = _driver("bad", [_dev("b:1")])
    previous, _, _ = _run([good, bad_ok])
    bad = _driver("bad", [], fail=True)
    results, emitted, failed = _run([good, bad], {good: previous[good], bad: previous[bad_ok]})
    assert failed == ["bad"]
    assert emitted[-1] == ["g:1", "b:1"]                       # last known, not dropped
    assert [d.instance_id for d in results[bad]] == ["b:1"]


def test_stop_between_drivers_ends_the_pass_without_further_emits():
    stop = threading.Event()
    first = _driver("first", [_dev("f:1")])

    class Stopper:
        __name__ = "stopper"

        @classmethod
        def discover(cls):
            stop.set()
            return [_dev("s:1")]

    never = _driver("never", [_dev("n:1")])
    results, emitted, _ = _run([first, Stopper, never], stop=stop)
    assert emitted == [["f:1"]]                                # nothing after stop()
    assert never.calls == []                                   # the pass ended
    assert results == {}                                       # previous handed back


def test_no_drivers_still_publishes_an_empty_pass():
    _, emitted, _ = _run([])
    assert emitted == [[]]


def test_a_slow_driver_is_logged_with_its_time(caplog):
    clock = _Clock()
    quick = _driver("quick", [], cost=0.2, clock=clock)
    slow = _driver("slow", [], cost=_SLOW_DISCOVER_S + 4.0, clock=clock)
    with caplog.at_level(logging.INFO):
        _run([quick, slow], clock=clock)
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("slow took 5.0 s" in m for m in msgs)
    assert not any("quick" in m for m in msgs)


# -- one port enumeration per pass -------------------------------------------------- #

def _port(device, hwid="USB VID:PID=0403:6001", description="USB Serial"):
    return SimpleNamespace(device=device, serial_number="", location=None,
                           hwid=hwid, description=description, manufacturer="")


@pytest.fixture
def ports(monkeypatch):
    """pyserial's comports(), counted; returns the mutable list it serves."""
    import serial.tools.list_ports as lp
    rows = [_port("COM3"), _port("COM4")]
    calls = []

    def comports():
        calls.append(1)
        return list(rows)

    monkeypatch.setattr(lp, "comports", comports)
    return SimpleNamespace(rows=rows, calls=calls)


def test_inside_a_scan_every_driver_sees_one_enumeration(ports):
    with port_scan():
        for _ in range(6):
            assert [p.device for p in discovery_ports()] == ["COM3", "COM4"]
    assert len(ports.calls) == 1
    assert serial_arbiter._scan_ports is None                  # cleared after the pass


def test_outside_a_scan_each_call_enumerates_afresh(ports):
    assert [p.device for p in discovery_ports()] == ["COM3", "COM4"]
    ports.rows.append(_port("COM5"))
    assert [p.device for p in discovery_ports()] == ["COM3", "COM4", "COM5"]
    assert len(ports.calls) == 2


def test_the_snapshot_is_released_even_when_the_pass_raises(ports):
    with pytest.raises(RuntimeError):
        with port_scan():
            raise RuntimeError("driver blew up")
    assert serial_arbiter._scan_ports is None


def test_bluetooth_ports_are_left_out(ports):
    ports.rows.append(_port("COM7", hwid=r"BTHENUM\{00001101-0000-1000-8000-00805F9B34FB}"))
    ports.rows.append(_port("COM8", hwid="n/a", description="Standard Serial over Bluetooth link"))
    assert [p.device for p in discovery_ports()] == ["COM3", "COM4"]


def test_discovery_ports_without_pyserial_is_empty(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_serial(name, *a, **k):
        if name.startswith("serial"):
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_serial)
    assert discovery_ports() == []


# -- the real serial drivers share the snapshot ------------------------------------- #

def test_two_serial_drivers_enumerate_once_per_pass(ports, monkeypatch):
    """TPG and QMS discovery, both pointed at ports that will not open, inside one
    port_scan(): one comports() call for the pass, not one per driver."""
    import ferrodac.devices.qms200 as qms
    import ferrodac.devices.tpg256a as tpg

    def cannot_open(port, baud, *a, **k):
        raise OSError(f"no such port {port}")

    monkeypatch.setattr(tpg, "_open_serial", cannot_open)
    monkeypatch.setattr(qms, "_open_serial", cannot_open)
    monkeypatch.setattr(tpg.TPG256ADevice, "_cache", {})
    monkeypatch.setattr(qms.QMS200Device, "_cache", {})
    monkeypatch.setattr(tpg.time, "sleep", lambda s: None)
    monkeypatch.setattr(qms.time, "sleep", lambda s: None)
    with port_scan():
        assert tpg.TPG256ADevice.discover() == []
        assert qms.QMS200Device.discover() == []
    assert len(ports.calls) == 1
