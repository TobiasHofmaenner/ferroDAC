"""DeviceManager shutdown lifecycle: the discovery worker's stop/start contract and
the bounded atexit reaper for parked threads (core.manager).

Pins:
  * a stop() that lands BEFORE the worker's run() begins still ends the loop (run()
    must never re-arm its own stop flag; the old code did and spun forever);
  * start() re-arms the worker, so start/scan/stop/wait works twice in a row;
  * the exit reaper is bounded: a parked thread that never finishes gets logged and
    the process is forced out with exit code 3 instead of hanging;
  * rapid DeviceManager start()/stop() cycles park nothing and the interpreter exits
    normally (rc 0). That one runs in a subprocess: the test runner's own os._exit
    (conftest) is exactly what hid the hang.
"""

import logging
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from ferrodac.core import manager as manager_mod
from ferrodac.core.manager import _DiscoveryWorker

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Found:
    """A minimal discovered-device stand-in (only instance_id is read)."""

    def __init__(self, iid):
        self.instance_id = iid


class _StubDriver:
    discoverable = True
    calls = 0

    @classmethod
    def discover(cls):
        cls.calls += 1
        return [_Found("stub-1")]


def _spin(app, cond, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def test_stop_before_run_does_not_spin():
    """stop() before run() begins (the GUI thread wins the race against the fresh OS
    thread) must still end the loop: run() returns at once instead of re-arming."""
    w = _DiscoveryWorker([], 0.05)
    w.stop()
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    t.join(1.0)
    assert not t.is_alive(), "run() re-armed the stop flag and spins forever"


@pytest.mark.ui
def test_restart_after_stop(qapp):
    """start() clears the stop event (on the calling thread, before the OS thread
    exists), so a stopped worker scans again on the next start()."""
    from qtpy.QtCore import Qt

    w = _DiscoveryWorker([_StubDriver], 0.05)
    got = []
    w.found.connect(got.append, Qt.DirectConnection)
    try:
        for cycle in range(2):
            got.clear()
            w.start()
            assert _spin(qapp, lambda: bool(got)), f"no scan on start #{cycle + 1}"
            assert [d.instance_id for d in got[0]] == ["stub-1"]
            w.stop()
            assert w.wait(2000), f"worker did not stop on cycle #{cycle + 1}"
    finally:
        w.stop()
        w.wait(2000)


def test_reaper_is_bounded(monkeypatch, caplog):
    """A parked thread that never finishes: the reaper waits only its budget, logs
    the stuck thread, and forces the exit with code 3 (no unbounded wait)."""

    class _Stuck:
        def wait(self, *args):
            return False                 # never finishes

        def __repr__(self):
            return "<stuck-parked-thread>"

    class _Exited(Exception):
        pass

    def _fake_exit(code):
        raise _Exited(code)

    monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(manager_mod, "_parked", [_Stuck()])
    monkeypatch.setattr(os, "_exit", _fake_exit)
    monkeypatch.setattr(logging, "shutdown", lambda: None)   # keep the runner's handlers

    t0 = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="manager"):
        with pytest.raises(_Exited) as exc:
            manager_mod._reap_parked()
    assert exc.value.args == (3,)
    assert time.monotonic() - t0 < 5.0
    assert "<stuck-parked-thread>" in caplog.text


def test_reaper_returns_when_nothing_is_stuck(monkeypatch):
    """Finished parked threads (or none at all) never trigger the forced exit."""

    class _Done:
        def wait(self, *args):
            return True

    def _fake_exit(code):                # pragma: no cover - must not be reached
        raise AssertionError(f"forced exit {code}")

    monkeypatch.setattr(os, "_exit", _fake_exit)
    monkeypatch.setattr(manager_mod, "_parked", [])
    manager_mod._reap_parked()
    monkeypatch.setattr(manager_mod, "_parked", [_Done(), _Done()])
    manager_mod._reap_parked()


_RAPID_SCRIPT = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    from qtpy.QtCore import QCoreApplication
    app = QCoreApplication([])
    import ferrodac.core.manager as M

    parks = []
    _orig_park = M._park_thread
    def _count_park(t):
        parks.append(t)
        _orig_park(t)
    M._park_thread = _count_park

    class SlowDriver:
        discoverable = True
        @classmethod
        def discover(cls):
            time.sleep(0.1)
            return []

    m = M.DeviceManager([SlowDriver], scan_interval=0.05)
    for _ in range(20):
        m.start()
        m.stop()
    print("parks=%d" % len(parks), flush=True)
""")


@pytest.mark.ui
def test_rapid_start_stop_process_exits():
    """20 rapid start()/stop() cycles with a slow discoverable driver park nothing,
    and the interpreter then exits normally (rc 0) well within 60 s."""
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    try:
        r = subprocess.run([sys.executable, "-c", _RAPID_SCRIPT.format(root=_ROOT)],
                           capture_output=True, text=True, cwd=_ROOT, env=env,
                           timeout=60)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"process did not exit within 60 s (exit hang): {exc.stderr!r}")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert "parks=0" in r.stdout, (r.stdout, r.stderr)


_STUCK_SCRIPT = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    from qtpy.QtCore import QCoreApplication, QThread
    app = QCoreApplication([])
    import ferrodac.core.manager as M

    class Stuck(QThread):
        def run(self):
            time.sleep(30)

    t = Stuck()
    t.start()
    M._park_thread(t)
""")


@pytest.mark.ui
def test_reaper_forces_exit_code_3_on_a_real_stuck_thread():
    """End to end with a real parked QThread: the interpreter exit is forced with
    code 3 after FERRODAC_REAP_TIMEOUT_S, with the stuck thread logged and every
    thread's traceback dumped (not a hang, not a Qt abort)."""
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen",
           "FERRODAC_REAP_TIMEOUT_S": "0.5"}
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, "-c", _STUCK_SCRIPT.format(root=_ROOT)],
                       capture_output=True, text=True, cwd=_ROOT, env=env, timeout=25)
    assert r.returncode == 3, (r.returncode, r.stderr)
    assert time.monotonic() - t0 < 20
    assert "Stuck" in r.stderr                       # the stuck thread is named
    assert "most recent call first" in r.stderr      # faulthandler all-thread dump
