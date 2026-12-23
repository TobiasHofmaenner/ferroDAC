"""The test process and the real app leave through normal interpreter finalisation.

The repo conftest used to end every Qt run with os._exit(), which skipped atexit:
coverage never wrote its data, and a teardown crash or exit hang (the
DeviceManager discovery race) stayed invisible. Windows are now disposed per test
(make_window + the autouse safety net) and swept when the session QApplication
fixture ends, so these pin:
  * a pytest run over several window-building UI tests reaches atexit and exits 0
    with no 'Fatal Python error';
  * ferrodac.ui.app.main() with an immediately scripted quit returns 0 and the
    process exits 0;
  * `coverage run` over a qapp test writes a non-empty data file, and so does a
    parallel run under pytest-cov (pytest-xdist workers; what CI runs).
Each runs in a subprocess: the exit is what is under test. The tests after them
pin the shutdown itself (MainWindow.closeEvent) and the fixtures that dispose of
test windows (the root conftest).
"""

import os
import subprocess
import sys
import textwrap

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# window-building tests: a plain MainWindow, the Timeline window, a standalone
# WaterfallPanel (a parentless chart top-level: left alive to interpreter exit it
# segfaulted the run 5/5 once os._exit was gone) and a tag jump that parks charts
_WINDOW_TESTS = [
    "tests/test_ui_smoke.py::test_mainwindow_constructs",
    "tests/test_ui_smoke.py::test_open_timeline_and_tick",
    "tests/test_ui_smoke.py::test_waterfall_autorange_ignores_markers",
    "tests/test_ui_smoke.py::test_jump_to_tag_parks_centered",
]

_ATEXIT_MARK = "STQ5-ATEXIT-REACHED"

# pytest.main() under an atexit marker registered FIRST, so it runs LAST: seeing it
# proves the process went through normal finalisation (os._exit skips atexit).
_PYTEST_SCRIPT = textwrap.dedent(f"""
    import atexit, sys
    atexit.register(lambda: (sys.stdout.write("{_ATEXIT_MARK}\\n"), sys.stdout.flush()))
    import pytest
    sys.exit(pytest.main(sys.argv[1:]))
""")


def _env(**extra):
    return {**os.environ, "QT_QPA_PLATFORM": "offscreen", **extra}


def test_window_suite_exits_cleanly(tmp_path):
    args = [sys.executable, "-c", _PYTEST_SCRIPT, "-q", "-p", "no:cacheprovider",
            f"--basetemp={tmp_path / 'bt'}", *_WINDOW_TESTS]
    try:
        r = subprocess.run(args, capture_output=True, text=True, cwd=_ROOT,
                           env=_env(), timeout=180)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"pytest did not exit within 180 s: {exc.stdout!r} {exc.stderr!r}")
    out = r.stdout + r.stderr
    assert "Fatal Python error" not in out, out
    assert r.returncode == 0, (r.returncode, out)
    assert "4 passed" in r.stdout, out
    assert _ATEXIT_MARK in r.stdout, f"atexit never ran (os._exit?):\n{out}"


_MAIN_SCRIPT = textwrap.dedent("""
    import sys
    from qtpy.QtCore import QTimer
    from qtpy.QtWidgets import QApplication

    _real_exec = QApplication.exec

    def _exec(*_a):
        app = QApplication.instance()
        QTimer.singleShot(300, lambda: [w.close() for w in app.topLevelWidgets()
                                        if w.isWindow() and w.isVisible()])
        QTimer.singleShot(1500, app.quit)          # backstop: closing quits already
        return _real_exec()

    QApplication.exec = staticmethod(_exec)

    from ferrodac.ui.app import main
    rc = main(["ferrodac"])
    print("MAIN-RETURNED", rc, flush=True)
    sys.exit(rc)
""")


# main() starts the real device discovery, and a subprocess has none of the conftest's
# guards: on 2026-12-23 these runs opened the ports of the instruments on the dev box
# and probed them (a meter's port was left at another baud rate, which spoilt a
# recording). The guard the fleet benches use comes first in every script.
_NO_REAL_PORTS = textwrap.dedent(f"""
    import sys
    sys.path.insert(0, {os.path.join(_ROOT, "tests", "harness")!r})
    from fleet_bench import _no_real_serial_ports
    _no_real_serial_ports()
    del sys.path[0]
""")


def _run_main(tmp_path, script: str):
    script = _NO_REAL_PORTS + script
    home = tmp_path / "home"
    home.mkdir()
    pypath = os.pathsep.join(p for p in (_ROOT, os.path.join(_ROOT, "server", "gen"),
                                         os.environ.get("PYTHONPATH")) if p)
    env = _env(HOME=str(home), USERPROFILE=str(home),
               XDG_CONFIG_HOME=str(tmp_path / "xdg-config"),
               XDG_DATA_HOME=str(tmp_path / "xdg-data"),
               XDG_CACHE_HOME=str(tmp_path / "xdg-cache"),
               XDG_STATE_HOME=str(tmp_path / "xdg-state"),
               FERRODAC_CONTROL_PORT="0",           # never contend for the default port
               PYTHONPATH=pypath)
    try:
        r = subprocess.run([sys.executable, "-c", script], capture_output=True,
                           text=True, cwd=str(tmp_path), env=env, timeout=120)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"the app did not exit within 120 s: {exc.stdout!r} {exc.stderr!r}")
    return r


_PORTS_SCRIPT = textwrap.dedent("""
    import serial
    from ferrodac.core.serial_arbiter import discovery_ports
    print("PORTS", [p.device for p in discovery_ports()])
    try:
        serial.Serial("/dev/ttyUSB99", 9600)      # no such port, should the guard be gone
    except serial.SerialException as exc:
        print("REFUSED", exc)
""")


def test_the_real_main_never_reaches_a_real_serial_port(tmp_path):
    pytest.importorskip("serial")
    r = _run_main(tmp_path, _PORTS_SCRIPT)
    assert "PORTS []" in r.stdout, r.stdout + r.stderr
    assert "never opens a real instrument port" in r.stdout, r.stdout + r.stderr


def test_real_main_quits_cleanly(tmp_path):
    r = _run_main(tmp_path, _MAIN_SCRIPT)
    out = r.stdout + r.stderr
    assert "MAIN-RETURNED 0" in r.stdout, out
    assert "Fatal Python error" not in out, out
    assert r.returncode == 0, (r.returncode, out)


# main() again, with the dashboard's CV runner and a benchmark worker thread running
# when the window closes, and the hub's shutdown step raising (after doing its work)
_FAILING_STEP_SCRIPT = textwrap.dedent("""
    import sys
    from qtpy.QtCore import QThread, QTimer
    from qtpy.QtWidgets import QApplication

    from ferrodac.ui import hubclient
    from ferrodac.ui.app import MainWindow, main
    from ferrodac.ui.benchmark import BenchmarkDialog

    _real_disconnect = hubclient.HubController.disconnect

    def _failing_disconnect(self):
        _real_disconnect(self)
        raise RuntimeError("SHUTDOWN-STEP-FAILED")

    hubclient.HubController.disconnect = _failing_disconnect
    _real_exec = QApplication.exec

    def _start_threads():
        for w in QApplication.instance().topLevelWidgets():
            if isinstance(w, MainWindow):
                w.dashboard._ensure_cv()            # the CV runner QThread
                w._bench_dlg = BenchmarkDialog(w)
                w._bench_dlg._thread = QThread()    # a benchmark worker thread
                w._bench_dlg._thread.start()
                print("THREADS-STARTED", flush=True)

    def _exec(*_a):
        app = QApplication.instance()
        QTimer.singleShot(100, _start_threads)
        QTimer.singleShot(400, lambda: [w.close() for w in app.topLevelWidgets()
                                        if isinstance(w, MainWindow)])
        QTimer.singleShot(2000, app.quit)          # backstop: closing quits already
        return _real_exec()

    QApplication.exec = staticmethod(_exec)
    rc = main(["ferrodac"])
    print("MAIN-RETURNED", rc, flush=True)
    sys.exit(rc)
""")


def test_real_main_exits_cleanly_when_a_shutdown_step_fails(tmp_path):
    """The hub's shutdown step raising skipped the dashboard's and the benchmark's:
    their QThreads were still running at exit, and Qt aborted the process
    ("QThread: Destroyed while thread '' is still running", SIGABRT)."""
    r = _run_main(tmp_path, _FAILING_STEP_SCRIPT)
    out = r.stdout + r.stderr
    assert "THREADS-STARTED" in r.stdout, out
    assert "SHUTDOWN-STEP-FAILED" in r.stderr, out        # the failure is reported
    assert "QThread: Destroyed" not in out, out
    assert "Fatal Python error" not in out, out
    assert "MAIN-RETURNED 0" in r.stdout, out
    assert r.returncode == 0, (r.returncode, out)


def test_coverage_data_is_written(tmp_path):
    pytest.importorskip("coverage")
    data_dir = tmp_path / "cov"
    data_dir.mkdir()
    args = [sys.executable, "-m", "coverage", "run",
            f"--data-file={data_dir / '.coverage'}",
            "-m", "pytest", "-q", "-p", "no:cacheprovider",
            f"--basetemp={tmp_path / 'bt'}",
            "tests/test_ui_smoke.py::test_mainwindow_constructs"]
    try:
        r = subprocess.run(args, capture_output=True, text=True, cwd=_ROOT,
                           env=_env(), timeout=180)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"coverage run did not exit within 180 s: {exc.stderr!r}")
    out = r.stdout + r.stderr
    assert r.returncode == 0, (r.returncode, out)
    # parallel = true in [tool.coverage.run] suffixes the name (.coverage.<host>.<pid>…)
    written = [p for p in data_dir.glob(".coverage*") if p.stat().st_size > 0]
    assert written, f"no coverage data written:\n{out}"


def _failing_after(real, message):
    """`real`, then a raise: a shutdown step that fails after doing its work."""
    def step(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError(message)
    return step


def _recording(calls, name, real):
    def step(*args, **kwargs):
        calls.append(name)
        return real(*args, **kwargs)
    return step


def _start_thread_owners(w):
    """Besides the device manager's discovery scan (running in every window): the
    dashboard's CV runner and a benchmark dialog's worker thread. closeEvent must
    stop all three, or Qt aborts the process when a QThread object that still runs
    is destroyed ("QThread: Destroyed while thread '' is still running")."""
    from qtpy.QtCore import QThread

    from ferrodac.ui.benchmark import BenchmarkDialog
    w.dashboard._ensure_cv()
    cv = w.dashboard._cv
    w._bench_dlg = BenchmarkDialog(w)
    bench = QThread()
    bench.start()                                         # its event loop: quit() ends it
    w._bench_dlg._thread = bench
    threads = {"device manager": w.manager._scan, "CV runner": cv, "benchmark": bench}
    for name, t in threads.items():
        assert t.isRunning(), name
    return threads


def _stop_leftovers(w, threads) -> None:
    """Only when an assertion failed: stop what the shutdown left running, so the
    test run does not abort in ~QThread."""
    w.manager.stop()
    threads["CV runner"].stop()
    threads["benchmark"].quit()
    for t in threads.values():
        t.wait(5000)


def test_a_failing_shutdown_step_skips_no_other_step(qapp, make_window):
    """MainWindow.closeEvent runs every shutdown step when an earlier one raises.
    When a raise skipped the rest, the device manager's discovery QThread, the
    dashboard's CV runner and the benchmark worker kept running, and Qt aborted the
    process at exit ("QThread: Destroyed while thread '' is still running",
    SIGABRT); the writer's final flush never ran either. The producers still stop
    before the writer's final flush."""
    w = make_window()
    threads = _start_thread_owners(w)
    assert w.store_writer is not None
    calls = []
    for obj, attr, name in ((w._bench_dlg, "close", "benchmark"),
                            (w.dashboard, "shutdown", "dashboard"),
                            (w.manager, "stop", "device manager"),
                            (w.engine, "shutdown", "engine"),
                            (w.store_writer, "stop", "store writer")):
        setattr(obj, attr, _recording(calls, name, getattr(obj, attr)))
    w.hub.disconnect = _failing_after(w.hub.disconnect, "a shutdown step failed")
    try:
        with pytest.raises(RuntimeError, match="a shutdown step failed"):
            w.close()                                     # the error still surfaces
        assert calls == ["benchmark", "dashboard", "device manager", "engine",
                         "store writer"]                  # all ran, producers first
        for name, t in threads.items():
            assert not t.isRunning(), f"the {name} thread is still running"
        assert w.engine._closed                           # the engine shut down
        assert w.store_writer._flusher is None            # the writer flushed, stopped
    finally:
        del w.hub.disconnect
        _stop_leftovers(w, threads)


def test_every_failing_shutdown_step_is_reported(qapp, make_window):
    """Two steps raise (the hub's and the device manager's): the engine and the
    store writer still shut down, and both errors surface, in step order."""
    w = make_window()
    assert w.store_writer is not None
    w.hub.disconnect = _failing_after(w.hub.disconnect, "the hub step failed")
    w.manager.stop = _failing_after(w.manager.stop, "the manager step failed")
    try:
        with pytest.raises(ExceptionGroup) as raised:
            w.close()
        assert [str(e) for e in raised.value.exceptions] == [
            "the hub step failed", "the manager step failed"]
        assert not w.manager._scan.isRunning()
        assert w.engine._closed
        assert w.store_writer._flusher is None
    finally:
        del w.hub.disconnect
        del w.manager.stop
        w.manager.stop()


def _repo_conftest(request):
    """The repository's root conftest module (the window disposal, the GC check)."""
    path = os.path.normcase(os.path.join(_ROOT, "conftest.py"))
    for plugin in request.config.pluginmanager.get_plugins():
        if os.path.normcase(getattr(plugin, "__file__", None) or "") == path:
            return plugin
    raise AssertionError("the root conftest is not loaded")


def test_the_shutdown_runs_once_and_the_disposal_does_not_repeat_it(
        qapp, make_window, request):
    """Qt delivers closeEvent on EVERY close() of a window that was never shown:
    the shutdown ran again on each, and the test fixtures' disposal closed it once
    more, relying on every step tolerating a second run. It runs once now, and the
    disposal leaves a window the test closed alone."""
    disposal = _repo_conftest(request)
    w = make_window()
    runs = []
    w.engine.shutdown = _recording(runs, "engine", w.engine.shutdown)
    w.close()
    w.close()
    assert runs == ["engine"]
    disposal._dispose_windows([w])
    assert runs == ["engine"]


def test_the_disposal_reports_every_window_that_failed_to_close(
        qapp, make_window, request):
    """The fixtures' disposal raises what every window's closeEvent raised, not
    only the first."""
    disposal = _repo_conftest(request)
    w1, w2 = make_window(), make_window()
    w1.hub.disconnect = _failing_after(w1.hub.disconnect, "the first window failed")
    w2.hub.disconnect = _failing_after(w2.hub.disconnect, "the second window failed")
    with pytest.raises(ExceptionGroup) as raised:
        disposal._dispose_windows([w1, w2])
    # (PySide prefixes "Error calling Python override of …closeEvent(): ")
    first, second = (str(e) for e in raised.value.exceptions)
    assert first.endswith("the first window failed"), first
    assert second.endswith("the second window failed"), second


def test_the_gc_check_fails_a_test_that_stops_or_replaces_the_collector(
        qapp, request):
    """The fixtures' GC check also fails a test that leaves the session's
    GUI-thread collector stopped or replaced (main's test_gui_thread_gc replaced it
    with its own and stopped that one: no collection for the rest of the session),
    and it puts the collector back."""
    from ferrodac import diagnostics
    check = _repo_conftest(request)._check_gui_thread_gc
    session = diagnostics._gc_timer
    assert session is not None and session.isActive()
    try:
        session.stop()
        with pytest.raises(pytest.fail.Exception, match="stopped the session's"):
            check()
        assert session.isActive()

        mine = diagnostics.install_gui_thread_gc(500)
        mine.stop()
        with pytest.raises(pytest.fail.Exception, match="replaced the session's"):
            check()
        assert diagnostics._gc_timer is session and session.isActive()
        check()                                           # all well again
    finally:
        diagnostics._gc_timer = session
        session.start()


def test_parallel_run_writes_the_workers_coverage_data(tmp_path):
    """What the CI test jobs run: pytest-xdist workers under pytest-cov exit cleanly
    and their data is combined into the one file COVERAGE_FILE names, holding lines
    only the workers ran (the controller never imports the app)."""
    pytest.importorskip("xdist")
    pytest.importorskip("pytest_cov")
    coverage = pytest.importorskip("coverage")
    data = tmp_path / ".coverage.ui"
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "2",
            "--cov", "--cov-report=", f"--basetemp={tmp_path / 'bt'}", *_WINDOW_TESTS[:2]]
    try:
        r = subprocess.run(args, capture_output=True, text=True, cwd=_ROOT,
                           env=_env(COVERAGE_FILE=str(data)), timeout=180)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"the parallel run did not exit within 180 s: {exc.stderr!r}")
    out = r.stdout + r.stderr
    assert r.returncode == 0, (r.returncode, out)
    assert "2 passed" in out, out
    assert "Fatal Python error" not in out and "node down" not in out, out
    assert data.is_file() and data.stat().st_size > 0, f"no combined data:\n{out}"
    cov = coverage.Coverage(data_file=str(data))
    cov.load()
    measured = {os.path.normcase(f).replace(os.sep, "/")
                for f in cov.get_data().measured_files()}
    assert any(f.endswith("ferrodac/ui/app.py") for f in measured), sorted(measured)
