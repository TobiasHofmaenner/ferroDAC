"""DeviceManager shutdown lifecycle: the discovery worker's stop/start contract and
the bounded atexit reaper for parked threads (core.manager).

Pins:
  * a stop() that lands BEFORE the worker's run() begins still ends the loop (run()
    must never re-arm its own stop flag; the old code did and spun forever);
  * start() re-arms the worker, so start/scan/stop/wait works twice in a row;
  * the exit reaper is bounded: a parked thread that never finishes gets logged and
    the process is forced out with exit code 3 instead of hanging; a non-finite,
    negative or non-numeric FERRODAC_REAP_TIMEOUT_S falls back to 15 s, a huge one
    is clamped per wait() call to what QThread.wait(unsigned long) accepts on every
    platform, and the all-thread dump goes to the diagnostics crash log when there
    is one (the windowed build has no stderr);
  * rapid DeviceManager start()/stop() cycles park nothing and the interpreter exits
    normally (rc 0). That one runs in a subprocess, because the exit itself is under
    test (the conftest's former os._exit is exactly what hid the hang).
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


class _Exited(Exception):
    pass


def _raise_exited(code):
    raise _Exited(code)


class _Stuck32:
    """A parked thread that never finishes, with QThread.wait(unsigned long)'s range
    on Windows (32 bit): a larger timeout raises OverflowError like the binding."""

    def __init__(self):
        self.waits = []

    def wait(self, ms):
        self.waits.append(ms)
        if not 0 <= ms <= 0xFFFFFFFF:
            raise OverflowError("int too big to convert")
        return False

    def __repr__(self):
        return "<stuck32>"


@pytest.mark.parametrize("raw, expected", [
    ("inf", 15.0), ("-inf", 15.0), ("nan", 15.0), ("-2", 15.0), ("soon", 15.0),
    ("", 15.0), ("1e20", 1e20), ("0", 0.0), ("2.5", 2.5),
])
def test_reap_timeout_env_is_hardened(monkeypatch, raw, expected):
    """FERRODAC_REAP_TIMEOUT_S accepts only finite values >= 0 (else 15 s), and the
    reaper still reaches os._exit(3) on a stuck thread with whatever budget the
    parse produced: no OverflowError/ValueError out of the reaper, no oversized
    wait() swallowed as "not stuck" (both ended in a Qt abort, rc 134)."""
    monkeypatch.setenv("FERRODAC_REAP_TIMEOUT_S", raw)
    budget = manager_mod._reap_timeout_from_env()
    assert budget == expected

    stuck = _Stuck32()
    monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", budget)
    monkeypatch.setattr(manager_mod, "_parked", [stuck])
    monkeypatch.setattr(os, "_exit", _raise_exited)
    monkeypatch.setattr(logging, "shutdown", lambda: None)
    with pytest.raises(_Exited) as exc:
        manager_mod._reap_parked()
    assert exc.value.args == (3,)
    assert stuck.waits and all(0 <= ms <= 2**31 - 1 for ms in stuck.waits)


def test_reap_timeout_env_unset_defaults_to_15(monkeypatch):
    monkeypatch.delenv("FERRODAC_REAP_TIMEOUT_S", raising=False)
    assert manager_mod._reap_timeout_from_env() == 15.0


def test_reaper_dumps_to_the_crash_log_without_stderr(monkeypatch, tmp_path):
    """The shipped windowed build (console=False) has sys.stderr None: the
    all-thread dump goes to diagnostics' open crash log instead of being lost, and
    the reaper still force-exits with code 3."""
    from ferrodac import diagnostics

    crash = open(tmp_path / "ferrodac.crash.log", "w", encoding="utf-8")
    try:
        monkeypatch.setattr(diagnostics, "_crash_file", crash)
        monkeypatch.setattr(sys, "stderr", None)
        monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", 0.1)
        monkeypatch.setattr(manager_mod, "_parked", [_Stuck32()])
        monkeypatch.setattr(os, "_exit", _raise_exited)
        monkeypatch.setattr(logging, "shutdown", lambda: None)
        with pytest.raises(_Exited) as exc:
            manager_mod._reap_parked()
    finally:
        crash.close()
    assert exc.value.args == (3,)
    assert "most recent call first" in (tmp_path / "ferrodac.crash.log").read_text()


def test_reaper_without_stderr_or_crash_log_still_exits(monkeypatch):
    """No crash log and no stderr: the dump is skipped, the forced exit is not."""
    from ferrodac import diagnostics

    monkeypatch.setattr(diagnostics, "_crash_file", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(manager_mod, "_REAP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(manager_mod, "_parked", [_Stuck32()])
    monkeypatch.setattr(os, "_exit", _raise_exited)
    monkeypatch.setattr(logging, "shutdown", lambda: None)
    with pytest.raises(_Exited) as exc:
        manager_mod._reap_parked()
    assert exc.value.args == (3,)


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
    # The reaper's own error line names the stuck thread. (A bare "Stuck" in stderr
    # would also match _park_thread's park-time warning, which proves nothing.)
    reaper_lines = [ln for ln in r.stderr.splitlines()
                    if "forcing exit with code 3" in ln and "Stuck" in ln]
    assert reaper_lines, r.stderr
    assert "most recent call first" in r.stderr      # faulthandler all-thread dump
