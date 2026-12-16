"""Pytest bootstrap for the whole repo.

Makes the existing ad-hoc self-tests and the server's gRPC e2e scripts runnable
under one `pytest` invocation: puts the repo root, the hub package and the
generated contract stubs on the path, and forces headless Qt so UI smoke tests
run without a display.

Isolation: before anything is imported, XDG_CONFIG_HOME points at a tmp dir and
HOME and USERPROFILE at `home/` under the session tmp dir (the `session_tmp`
fixture). Once Qt is loaded, the app's settings store,
ferrodac.ui._common.app_settings(), is switched to an INI file under
`settings/` in that dir (QSettings.setDefaultFormat + setPath), so no test reads
or writes the real settings (the Windows registry, the macOS plist,
~/.config/ferroDAC).

Qt window lifetime: every MainWindow a test builds through `make_window` is
deleted when that test ends, an autouse safety net deletes any other new
MainWindow/TimelineWindow, and the session `qapp` fixture sweeps what is left
while the QApplication is still alive. Widgets that survive to interpreter exit
are deleted by PySide's QCoreApplication teardown, where destroying a chart's
graphics items drops Python references that re-enter widget and QGraphicsScene
teardown mid-destruction (SIGSEGV); with them gone the run exits through normal
finalisation (atexit handlers, coverage data, the real exit status).

Selection: a test that uses a Qt fixture (qapp, make_window, control_surface) is
marked `ui` at collection, before -m selection, so the Qt-free gates (-m "not ui",
incl. Windows) never run it whatever its own marks say.

Temp dirs: for the session, tempfile's default directory is under pytest's basetemp,
so the ad-hoc tempfile.mkdtemp() dirs tests make are pruned with it (pytest keeps the
3 most recent runs); the XDG config dir and the session tmp dir made at import are
removed at unconfigure.

Strict skips: with FERRODAC_STRICT_SKIPS=1 (set in CI) a test or module skipped
because pytest.importorskip could not import a locked dependency fails the session —
in a `uv sync`-ed environment that is a broken install, not an optional feature.
Under pytest-xdist the skips reach the controller as reports and fail it the same.

Parallel runs (pytest-xdist, `-n`): every worker is its own process and imports this
file itself, so each has its own XDG config dir, HOME, settings INI, basetemp and
QApplication. `-n` without `--dist` schedules with worksteal. What one test leaves
behind in its process meets the next test on that worker, in an order that changes
from run to run: a test that changes garbage collection (on/off, or the GUI-thread
collector) fails at its own teardown and the state is put back. worksteal ignores
`xdist_group` marks (pytest_cmdline_main below). Memory, not only cores, limits the
worker count: about 0.5 GiB per worker for the full suite.
"""

import gc
import os
import re
import shutil
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Pin the SAME Qt binding the app uses (ferrodac._qtbinding prefers PySide6), so
# tests exercise the real binding — and so QtWebEngine (PySide6-only here) is found.
os.environ.setdefault("QT_API", "pyside6")

# Isolate the ferrodac config dir (Python-device defs, connector/pairing tokens —
# everything under default_config_dir()) into a throwaway tempdir for the whole run,
# so tests neither inherit the developer's real ~/.config/ferrodac NOR leak into it.
# A leftover python_devices.json is not benign: MainWindow._restore_python_devices()
# re-mints it on construction, and that device's async connect-worker fires
# active_changed → _rebuild_device_ports, which garbage-collects an unrouted synthetic
# source mid-test — the race that made test_chart_dimensional_routing_gate_and_migration
# fail whenever the config dir held a persisted def (deterministic in isolation on a dev
# machine, order-sensitive in-suite once any earlier test had persisted one).
# Removed in pytest_unconfigure.
_XDG_DIR = tempfile.mkdtemp(prefix="ferrodac-test-xdg-")
os.environ["XDG_CONFIG_HOME"] = _XDG_DIR

# Isolate the home directory the same way: os.path.expanduser("~") reads HOME on
# POSIX and USERPROFILE on Windows, and the code under test writes below it (the
# spectral-library cache ~/Documents/ferroDAC/library is created when
# ferrodac.analysis.library is imported; the extensions root and the Documents
# fallbacks resolve there). Set before any ferrodac import. Removed in
# pytest_unconfigure.
_SESSION_TMP = tempfile.mkdtemp(prefix="ferrodac-test-")
_HOME = os.path.join(_SESSION_TMP, "home")
os.makedirs(_HOME)
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME
# Where app_settings() keeps its INI file once _isolate_qsettings() has run.
_SETTINGS_DIR = os.path.join(_SESSION_TMP, "settings")

_ROOT = os.path.dirname(os.path.abspath(__file__))
for _p in (_ROOT,
           os.path.join(_ROOT, "server"),        # hub.* (server-side servicer)
           os.path.join(_ROOT, "server", "gen"),  # ferrodac_contract.* stubs
           os.path.join(_ROOT, "server", "tests")):  # the e2e scripts, by name
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import pytest

# Top-level window classes (matched by class name, so this file never imports the
# app) that the per-test safety net disposes when a test leaves one behind.
_TEST_WINDOW_CLASSES = ("MainWindow", "TimelineWindow")


def _qapplication():
    """The running QApplication, or None. Never imports Qt into a Qt-free run."""
    qtw = sys.modules.get("PySide6.QtWidgets")
    if qtw is None:
        return None
    app = qtw.QApplication.instance()
    return app if isinstance(app, qtw.QApplication) else None


_qsettings_isolated = False


def _isolate_qsettings() -> None:
    """Switch app_settings() to an INI file under the session tmp dir: it opens
    QSettings(QSettings.defaultFormat(), UserScope, "ferroDAC", "ferroDAC"), so
    the default format and that format's UserScope path decide where it lands.
    Applies to QSettings objects built afterwards; idempotent."""
    global _qsettings_isolated
    if _qsettings_isolated:
        return
    from qtpy.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                      _SETTINGS_DIR)
    _qsettings_isolated = True


def _is_test_window(w) -> bool:
    return any(c.__name__ in _TEST_WINDOW_CLASSES for c in type(w).__mro__)


def _process_deferred_deletes() -> None:
    from qtpy.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _dispose_window(w) -> None:
    """Delete one top-level window now, while the QApplication is alive: close it if
    it is visible, deleteLater(), deliver the deferred delete, collect the Python
    cycles that release, and deliver the deletes that collection queued."""
    import shiboken6
    if shiboken6.isValid(w):
        if w.isVisible():
            w.close()                    # the app's own shutdown (closeEvent)
        mgr = getattr(w, "manager", None)
        if mgr is not None:
            # closeEvent stops the device manager only for a SHOWN window; a hidden
            # one (most tests) left its discovery QThread running, and a process
            # that exited within a scan of its last window aborted in ~QThread
            # ("QThread: Destroyed while thread is still running"). stop() is
            # idempotent, wakes the scan loop at once and parks a thread still
            # probing for the exit reaper.
            try:
                mgr.stop()
            except Exception:            # noqa: BLE001 — disposal is best-effort
                pass
        w.deleteLater()
    _process_deferred_deletes()
    gc.collect()
    _process_deferred_deletes()


def _sweep_windows(app) -> None:
    """Session end: delete every remaining MainWindow/TimelineWindow and every
    top-level that is or holds a QGraphicsView (e.g. a chart panel a test built
    without a window), then collect."""
    import shiboken6
    from qtpy.QtWidgets import QGraphicsView
    gc.collect()
    left = [w for w in app.topLevelWidgets()
            if _is_test_window(w) or isinstance(w, QGraphicsView)
            or w.findChildren(QGraphicsView)]
    for w in left:
        if shiboken6.isValid(w):
            if w.isVisible():
                w.close()
            w.deleteLater()
    _process_deferred_deletes()
    gc.collect()
    _process_deferred_deletes()


@pytest.fixture(scope="session")
def qapp():
    """A single QApplication for the UI smoke tests. On teardown it deletes the
    windows still alive (see the module docstring) so the interpreter can exit
    normally."""
    from qtpy.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    _isolate_qsettings()
    # Mirror the app's segfault guard (ferrodac-segfault-gc): cyclic GC of a
    # QObject-with-timer on a non-GUI thread corrupts Qt → SIGSEGV. UI tests spin
    # real worker threads (hub agent/viewer/docs sync), so without this the cyclic
    # collector can fire on one of them and crash teardown. gc.disable() + a
    # GUI-thread collector is exactly what app.main() installs.
    try:
        from ferrodac.diagnostics import install_gui_thread_gc
        install_gui_thread_gc()
    except Exception:                       # noqa: BLE001 — guard is best-effort
        pass
    yield app
    _sweep_windows(app)


@pytest.fixture(scope="session")
def session_tmp():
    """The session's tmp root: it holds the isolated HOME (``home/``) and the
    settings store (``settings/``)."""
    import pathlib
    return pathlib.Path(_SESSION_TMP)


@pytest.fixture(autouse=True)
def _isolated_settings():
    """Safety net for tests that use Qt without the qapp fixture (or build their
    own QApplication): once QtCore is loaded, settings are isolated before the
    test runs. Never imports Qt into a Qt-free run."""
    if "PySide6.QtCore" in sys.modules:
        _isolate_qsettings()


@pytest.fixture
def make_window(qapp, tmp_path):
    """Factory for real offscreen MainWindows: ``make_window(app_dir=None, **kw)``.

    Each call builds a fresh Engine and DeviceManager(load_builtin_drivers()) and a
    MainWindow whose data root (store, projects, tags, session) is ``app_dir``, or
    a fresh ``tmp_path/app<N>`` when omitted; other keywords go to MainWindow.
    Every window it made is disposed, newest first, when the test ends.
    """
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.ui.app import MainWindow

    made = []

    def make(app_dir=None, **kw):
        if app_dir is None:
            app_dir = tmp_path / f"app{len(made)}"
        engine = Engine()
        manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
        w = MainWindow(manager, engine, app_dir=app_dir, **kw)
        made.append(w)
        return w

    yield make
    for w in reversed(made):
        _dispose_window(w)


def _gui_gc_collector_running() -> bool:
    """Whether the GUI-thread garbage collector the qapp fixture installed
    (ferrodac.diagnostics.install_gui_thread_gc) is running. Never imports Qt or
    the app into a run that has not loaded them."""
    diag = sys.modules.get("ferrodac.diagnostics")
    timer = getattr(diag, "_gc_timer", None)
    if timer is None:
        return False
    import shiboken6
    return shiboken6.isValid(timer) and timer.isActive()


@pytest.fixture(autouse=True)
def _gc_state_unchanged():
    """A test leaves garbage collection as it found it: automatic collection on or
    off, and the GUI-thread collector running.

    The qapp fixture switches automatic collection off for the rest of the process
    and collects on the GUI thread instead (install_gui_thread_gc). A test that
    switched it back on let the collector run on worker threads from then on, and
    a QObject that owns a timer freed there crashed a LATER test with a segfault
    in QTimerInfoList::activateTimers (2026-12-16: a full serial run died in
    test_samples_ui after test_hub_projects re-enabled it; under pytest-xdist the
    crash moved to whichever test that worker ran next). A test that stopped the
    collector left the process collecting nothing. Either fails here, at the test
    that did it, and the state is put back for the next test."""
    enabled = gc.isenabled()
    collector = _gui_gc_collector_running()
    yield
    changed = []
    if gc.isenabled() != enabled:
        changed.append("automatic garbage collection was "
                       + ("switched off" if enabled else "switched back on"))
        if enabled:
            gc.enable()
        else:
            gc.disable()
    if collector and not _gui_gc_collector_running():
        changed.append("the GUI-thread garbage collector (install_gui_thread_gc) "
                       "was stopped")
        _restart_gui_gc_collector()
    if changed:
        pytest.fail("the test changed process-wide garbage collection: "
                    + "; ".join(changed) + " — restore the previous state",
                    pytrace=False)


def _restart_gui_gc_collector() -> None:
    from ferrodac.diagnostics import install_gui_thread_gc
    install_gui_thread_gc()


@pytest.fixture(autouse=True)
def _dispose_leftover_windows():
    """Safety net: a MainWindow or TimelineWindow top-level created during the test
    and still alive after it (built without make_window, or opened by the app) is
    disposed here, so no window outlives its test."""
    app = _qapplication()
    if app is not None:
        import shiboken6
        before = {shiboken6.getCppPointer(w)[0] for w in app.topLevelWidgets()
                  if _is_test_window(w)}
    else:
        before = set()
    yield
    app = _qapplication()
    if app is None:
        return
    import shiboken6
    new = [w for w in app.topLevelWidgets()
           if _is_test_window(w) and shiboken6.getCppPointer(w)[0] not in before]
    for w in new:
        _dispose_window(w)


# -- selection: Qt-fixture tests are `ui` ------------------------------------------
# Fixtures that build or need the QApplication (control_surface: tests/conftest.py).
_QT_FIXTURES = frozenset({"qapp", "make_window", "control_surface"})


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    """Mark every test that uses a Qt fixture `ui`. tryfirst: the mark plugin's -m
    deselection runs in this same hook and must see the marker."""
    for item in items:
        if (_QT_FIXTURES.intersection(getattr(item, "fixturenames", ()))
                and item.get_closest_marker("ui") is None):
            item.add_marker(pytest.mark.ui)


# -- parallel runs (pytest-xdist) ---------------------------------------------------
@pytest.hookimpl(wrapper=True)
def pytest_cmdline_main(config):
    """`-n N` without `--dist` schedules with `worksteal`, not xdist's `load`.

    `load` hands each worker runs of consecutive tests, and a run it has handed out
    stays with that worker: the QtWebEngine doc tests (~2 min in all) landed on one
    worker and held the whole -n 14 run at 128 s while the other 13 sat idle from
    52 s on. `worksteal` lets an idle worker take half of a busy one's queue: 69 s.
    An explicit --dist (load, loadfile, ...) is left alone. A wrapper, so this runs
    before xdist's own hook turns an unset --dist into `load` (a tryfirst hook in a
    plugin registered before xdist, `-p conftest`, would run after it).

    worksteal ignores `@pytest.mark.xdist_group` (only `--dist loadgroup` honours it,
    and loadgroup is built on `load`), so the mark cannot keep tests together or off
    other workers here; test_harness fails a test file that uses it. A test that must
    not run beside others gets its own marker, deselected from the parallel run and
    run in a second, serial pass."""
    opt = config.option
    if getattr(opt, "numprocesses", None) and getattr(opt, "dist", "no") == "no" \
            and not getattr(opt, "distload", False):
        opt.dist = "worksteal"
    return (yield)


# -- temp dirs ---------------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def _tempfile_under_basetemp(tmp_path_factory):
    """Point tempfile's default directory (tempfile.tempdir) at basetemp/tempfile for
    the session: mkdtemp()/mkstemp()/TemporaryDirectory() without an explicit dir —
    in tests and in the code under test — land there and are pruned with the
    basetemp by pytest's retention instead of piling up in the system temp dir.
    Restores the previous value at session end."""
    saved = tempfile.tempdir
    tempfile.tempdir = str(tmp_path_factory.mktemp("tempfile", numbered=False))
    try:
        yield
    finally:
        tempfile.tempdir = saved


def pytest_unconfigure(config):
    """Remove the dirs this process made at import (above): the XDG config dir and
    the session tmp dir (HOME, the settings INI). Every pytest process makes its own,
    and under -n that is the controller and every worker: left behind, each run added
    one pair per process to the system temp dir. Session fixtures (the qapp sweep)
    have ended by now; ignore_errors covers a file Windows still holds open."""
    shutil.rmtree(_XDG_DIR, ignore_errors=True)
    shutil.rmtree(_SESSION_TMP, ignore_errors=True)


# -- FERRODAC_STRICT_SKIPS: a skipped locked import fails the session -------------
# importorskip targets that are NOT locked dependencies (absent from uv.lock), so
# skipping on them is expected even under FERRODAC_STRICT_SKIPS. Every other module
# a "could not import" skip names is treated as locked.
_OPTIONAL_IMPORTS = frozenset({
    "xarray",                                      # test_plugin_sdk's dataset export
    "scipy",                                       # test_nnls's dev-box cross-check
})
# pytest.importorskip's reason: "could not import 'mod': <error>" (the report text
# carries pytest's "Skipped: " prefix).
_IMPORT_SKIP = re.compile(r"(?:Skipped: )?could not import (['\"])(?P<mod>.+?)\1")
_strict_skip_hits = []                             # (nodeid, reason) per offending skip


def _locked_import_skip(reason):
    """The module an importorskip skip reason names when it is a locked dependency
    (any module outside _OPTIONAL_IMPORTS), else None. Skips that are not import
    failures (platform skips such as the Windows docs_* e2e skip, explicit
    pytest.skip calls, minversion skips) give None."""
    m = _IMPORT_SKIP.match(reason)
    if m is None:
        return None
    mod = m.group("mod")
    return None if mod.split(".")[0] in _OPTIONAL_IMPORTS else mod


def _note_strict_skip(report):
    if os.environ.get("FERRODAC_STRICT_SKIPS") != "1":
        return
    if not report.skipped or hasattr(report, "wasxfail"):
        return
    if isinstance(report.longrepr, tuple):          # (path, lineno, reason)
        reason = str(report.longrepr[2])
        if _locked_import_skip(reason) is not None:
            _strict_skip_hits.append((report.nodeid, reason))


def pytest_runtest_logreport(report):
    _note_strict_skip(report)                       # importorskip in a test


def pytest_collectreport(report):
    _note_strict_skip(report)                       # module-level importorskip


def pytest_sessionfinish(session):
    """A skipped locked import fails an otherwise green run (exit status 1)."""
    if _strict_skip_hits and session.exitstatus in (pytest.ExitCode.OK,
                                                    pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter):
    if _strict_skip_hits:
        terminalreporter.section(
            "FERRODAC_STRICT_SKIPS: locked dependencies could not be imported",
            red=True)
        for nodeid, reason in _strict_skip_hits:
            terminalreporter.line(f"{nodeid}: {reason}")
