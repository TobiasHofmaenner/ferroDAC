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
Each runs in a subprocess: the exit is what is under test.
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


def test_real_main_quits_cleanly(tmp_path):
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
        r = subprocess.run([sys.executable, "-c", _MAIN_SCRIPT], capture_output=True,
                           text=True, cwd=str(tmp_path), env=env, timeout=120)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"the app did not exit within 120 s: {exc.stdout!r} {exc.stderr!r}")
    out = r.stdout + r.stderr
    assert "MAIN-RETURNED 0" in r.stdout, out
    assert "Fatal Python error" not in out, out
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
