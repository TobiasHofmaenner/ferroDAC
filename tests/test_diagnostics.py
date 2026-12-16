"""The crash / threading diagnostics turn a bare segfault (or an off-thread Qt
call) into a readable trace (ferrodac.diagnostics). Run in subprocesses so the
process-global handlers + a deliberate SIGSEGV don't touch the test runner.
"""

import os
import subprocess
import sys
import textwrap

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(prog: str):
    return subprocess.run([sys.executable, "-c", prog],
                          capture_output=True, text=True, cwd=_ROOT)


def test_faulthandler_dumps_python_traceback_on_segfault():
    prog = ('import sys; sys.path.insert(0, ".");'
            'from ferrodac.diagnostics import _install_faulthandler as f; f("");'
            'import faulthandler; faulthandler._sigsegv()')   # std-lib SIGSEGV trigger
    r = _run(prog)
    assert r.returncode != 0                              # killed by the signal
    assert "Segmentation fault" in r.stderr               # …but now with a trace
    assert "most recent call first" in r.stderr           # the Python stack


@pytest.mark.ui
def test_qt_thread_guard_flags_off_thread_timer():
    pytest.importorskip("qtpy")
    prog = (
        'import os, sys, threading, time;'
        'os.environ["QT_QPA_PLATFORM"] = "offscreen"; sys.path.insert(0, ".");'
        'from qtpy.QtWidgets import QApplication; app = QApplication([]);'
        'from ferrodac.diagnostics import install; install("");'
        'from qtpy.QtCore import QTimer;'
        'threading.Thread(target=lambda: QTimer().start(50),'
        ' name="hub-projects", daemon=True).start(); time.sleep(0.4)')
    out = _run(prog).stderr
    # The exact bug: a QTimer started on a raw worker thread → flagged with origin.
    # The Qt warning TEXT varies by version ("Timers can only be used with threads
    # started with QThread" vs "current thread's event dispatcher has already been
    # destroyed"), so assert the STABLE bits: our origin annotation + the thread.
    assert "[Qt]" in out                                  # a Qt message was captured
    assert ("Timers can only be used" in out
            or "event dispatcher has already been destroyed" in out
            or "startTimer" in out)
    assert "off the GUI thread: True" in out
    assert "hub-projects" in out                          # the offending thread named



# The GUI watchdog reads the main thread's stack from its own thread. It kept the
# last stall's frame until the next stall and dropped it there: the frame's locals
# (GUI objects) were freed on the watchdog thread, Qt warned "QObject::killTimer:
# Timers cannot be stopped from another thread", and the main thread SIGSEGVed in
# processEvents (2026-12-16, 6 of 6 runs; the warning was in a user's crash log).
_WATCHDOG_PROG = textwrap.dedent("""
    import gc, os, sys, threading, time
    os.environ["QT_QPA_PLATFORM"] = "offscreen"; sys.path.insert(0, ".")
    from qtpy.QtCore import QTimer
    from qtpy.QtWidgets import QApplication
    app = QApplication([])
    gc.disable()                                  # as main() does
    from ferrodac import diagnostics
    diagnostics.install("")                       # flags a cross-thread timer stop
    heartbeat = diagnostics.install_gui_watchdog(threshold_ms=300)
    died = []

    class Sentinel:
        def __del__(self):
            died.append(threading.current_thread().name)

    def stall_holding_gui_objects():
        sentinel = Sentinel()
        timer = QTimer()
        timer.start(1000)
        time.sleep(1.0)               # the watchdog reads this frame while stalled

    def pump(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    pump(0.5)
    stall_holding_gui_objects()
    pump(1.0)
    time.sleep(1.0)                   # a second stall
    pump(1.0)
    print("SENTINEL-DIED-ON", died, flush=True)
""")


@pytest.mark.ui
def test_gui_watchdog_never_frees_a_gui_frame_on_its_own_thread():
    pytest.importorskip("qtpy")
    r = _run(_WATCHDOG_PROG)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out                         # no SIGSEGV
    assert "Timers cannot be stopped from another thread" not in out, out
    # the stalled function's locals died on the GUI thread, once the stall was over
    assert "SENTINEL-DIED-ON ['MainThread']" in r.stdout, out
    # …and the stall log still names where the GUI thread was
    assert "GUI thread stalled" in r.stderr, out
    assert "in stall_holding_gui_objects" in r.stderr, out
    assert "time.sleep(1.0)" in r.stderr, out             # with the source line


# ── the log + crash dump survive a relaunch (quality-F25) ─────────────────────
# A relaunch after a crash used to truncate both files ('w'), destroying the
# evidence. Now the previous run's file is shifted to .1 (.1 → .2 … up to .3).
# Each "launch" is its own subprocess, like the real thing.

_REFUSE_RENAMES = ('import os\n'
                   'def _refuse(*a, **k): raise PermissionError("in use")\n'
                   'os.rename = os.replace = _refuse\n')


def _launch_logging(log_dir, marker: str, prelude: str = "") -> str:
    prog = (prelude
            + 'import sys, logging; sys.path.insert(0, ".")\n'
            'from ferrodac.ui.app import _setup_logging\n'
            f'path = _setup_logging({str(log_dir)!r})\n'
            f'logging.getLogger("app").info({marker!r})\n'
            'print(path)\n')
    r = _run(prog)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _launch_crash_log(log_dir, marker: str, prelude: str = "") -> None:
    prog = (prelude
            + 'import sys; sys.path.insert(0, ".")\n'
            'from ferrodac.diagnostics import _install_faulthandler, _write\n'
            f'_install_faulthandler({str(log_dir)!r})\n'
            f'_write({marker!r} + "\\n")\n')
    r = _run(prog)
    assert r.returncode == 0, r.stderr


def _read(path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.mark.ui
def test_previous_log_survives_relaunch(tmp_path):
    pytest.importorskip("qtpy")
    path = _launch_logging(tmp_path, "first-run-marker")
    assert path == str(tmp_path / "ferrodac.log")
    _launch_logging(tmp_path, "second-run-marker")
    log, prev = tmp_path / "ferrodac.log", tmp_path / "ferrodac.log.1"
    assert "first-run-marker" in _read(prev)           # the previous run survives…
    assert "second-run-marker" not in _read(prev)
    assert "second-run-marker" in _read(log)           # …and this run starts fresh
    assert "first-run-marker" not in _read(log)


@pytest.mark.ui
def test_log_appends_when_rotation_is_refused(tmp_path):
    # A second instance on Windows holds the file open → the rename fails; the
    # new run must still log (appending), not lose its handler.
    pytest.importorskip("qtpy")
    _launch_logging(tmp_path, "first-run-marker")
    _launch_logging(tmp_path, "second-run-marker", prelude=_REFUSE_RENAMES)
    text = _read(tmp_path / "ferrodac.log")
    assert "first-run-marker" in text and "second-run-marker" in text
    assert not (tmp_path / "ferrodac.log.1").exists()


def test_crash_log_rotated(tmp_path):
    for i in range(1, 6):                              # five launches
        _launch_crash_log(tmp_path, f"run-{i}-marker")
    crash = tmp_path / "ferrodac.crash.log"
    assert "run-5-marker" in _read(crash)
    assert "run-4-marker" in _read(tmp_path / "ferrodac.crash.log.1")
    assert "run-3-marker" in _read(tmp_path / "ferrodac.crash.log.2")
    assert "run-2-marker" in _read(tmp_path / "ferrodac.crash.log.3")
    assert not (tmp_path / "ferrodac.crash.log.4").exists()   # capped at .3
    for i in (1, 2, 3, 4):
        assert f"run-{i}-marker" not in _read(crash)


def test_crash_log_appends_when_rotation_is_refused(tmp_path):
    _launch_crash_log(tmp_path, "run-1-marker")
    _launch_crash_log(tmp_path, "run-2-marker", prelude=_REFUSE_RENAMES)
    text = _read(tmp_path / "ferrodac.crash.log")
    assert "run-1-marker" in text and "run-2-marker" in text
    assert not (tmp_path / "ferrodac.crash.log.1").exists()
