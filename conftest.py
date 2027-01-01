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
closed (the app's shutdown, shown or not, unless the test closed it) and deleted
when that test ends, an autouse safety net deletes any other new
MainWindow/TimelineWindow, and the session `qapp` fixture sweeps what is left
while the QApplication is still alive. Widgets that survive to interpreter exit
are deleted by PySide's QCoreApplication teardown, where destroying a chart's
graphics items drops Python references that re-enter widget and QGraphicsScene
teardown mid-destruction (SIGSEGV); with them gone the run exits through normal
finalisation (atexit handlers, coverage data, the real exit status).

Garbage collection: the session `qapp` fixture switches automatic collection off
and drains it from a GUI-thread timer, as the app does (install_gui_thread_gc); an
autouse check fails any later test that leaves it switched on or that stops or
replaces that timer.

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
# Keep the graphics card out of it. Every main window asks Qt which cameras there are;
# that loads Qt's FFmpeg plugin, which tries out each hardware video codec and so starts
# the vendor's compute stack (CUDA on NVIDIA). A run does that thousands of times, wakes
# a sleeping card each time and is slower for it. Nothing here needs a hardware codec.
# Both names have to be set: the plugin opens the card for either one.
for _codec in ("ENCODING", "DECODING"):
    os.environ.setdefault(f"QT_FFMPEG_{_codec}_HW_DEVICE_TYPES", "")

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


def _dispose_window(w):
    """Delete one top-level window now, while the QApplication is alive: close it
    (the app's own shutdown) unless the test already did, deleteLater(), deliver the
    deferred delete, collect the Python cycles that release, and deliver the deletes
    that collection queued. Returns the exception closeEvent raised, if any (the
    disposal completes anyway; _dispose_windows raises it once every window is
    gone)."""
    import shiboken6
    error = None
    if shiboken6.isValid(w):
        # closeEvent is the app's shutdown. Qt delivers it on EVERY close() of a
        # window that was never shown (most test windows; a shown window only on
        # the first), so a test's own close() and this one would both run it. A
        # MainWindow records that its shutdown ran (`_shut_down`, set by closeEvent,
        # which also runs it only once): one the test closed is not closed again.
        # A TimelineWindow's closeEvent is written to run twice (the app closes it
        # again at quit). Until 2026-12 only VISIBLE windows were closed here: every
        # hidden one left six threads running for the rest of the session (the
        # engine's three bus pumps, the store writer's flusher, the task pool's
        # worker, the procedures dispatcher), over a thousand late in a full run,
        # which slowed it, and a crash's faulthandler dump lists only the newest 100
        # threads, so it no longer showed the crashing one.
        if not getattr(w, "_shut_down", False):
            try:
                w.close()
            except Exception as e:       # noqa: BLE001 — raised by _dispose_windows
                error = e
        mgr = getattr(w, "manager", None)
        if mgr is not None:
            # A window that left its device manager running (closeEvent raised
            # before stopping it) kept its discovery QThread, and a process that
            # exited within a scan of its last window aborted in ~QThread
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
    return error


def _dispose_windows(windows) -> None:
    """Dispose every window in order, then raise what their closeEvents raised: one
    exception as is, several as an ExceptionGroup holding them all. A test whose
    window cannot shut down cleanly (e.g. a fake that the shutdown calls into)
    errors at teardown, after all its windows are gone."""
    errors = [e for e in (_dispose_window(w) for w in windows) if e is not None]
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup(f"closeEvent raised in {len(errors)} windows", errors)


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


#: True once the qapp fixture has switched automatic garbage collection off for the
#: session (install_gui_thread_gc); from then on it must stay off (see
#: _automatic_gc_stays_off).
_gui_thread_gc = False
#: The GUI-thread collector timer the qapp fixture started; it must keep running.
_session_gc_timer = None


@pytest.fixture(scope="session")
def qapp():
    """A single QApplication for the UI smoke tests. On teardown it deletes the
    windows still alive (see the module docstring) so the interpreter can exit
    normally."""
    global _gui_thread_gc, _session_gc_timer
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
        _session_gc_timer = install_gui_thread_gc()
        _gui_thread_gc = True
    except Exception:                       # noqa: BLE001 — guard is best-effort
        pass
    yield app
    _sweep_windows(app)


@pytest.fixture(autouse=True)
def _automatic_gc_stays_off():
    """Once the qapp fixture has switched automatic garbage collection off and
    started the GUI-thread collector, a test that leaves automatic collection ON,
    or the collector stopped or replaced, fails here (_check_gui_thread_gc)."""
    yield
    if _gui_thread_gc:
        _check_gui_thread_gc()


def _check_gui_thread_gc() -> None:
    """Fail the running test (after repairing the state) when automatic garbage
    collection is on or the session's GUI-thread collector timer no longer runs.

    With automatic collection on, a collection runs on whichever thread allocates;
    on a worker thread it frees QObjects there (a cross-thread destruction), and
    the process SIGSEGVs later, in some other test's processEvents (2026-12-16: one
    test's unconditional gc.enable() crashed full suites at random points from then
    on). A test that pauses the collector restores the state it found: ``was =
    gc.isenabled()`` … ``if was: gc.enable()``. Without the collector timer, cycles
    are never collected for the rest of the session (main's test_gui_thread_gc
    replaced it with a timer of its own and stopped that one, so the session's was
    deleted). A test that installs a collector of its own puts the session's back:
    ``diagnostics._gc_timer = <the one it found>``."""
    global _session_gc_timer
    import shiboken6

    from ferrodac import diagnostics
    problems = []
    if gc.isenabled():
        gc.disable()
        problems.append("left automatic garbage collection ON for the rest of the "
                        "session (the qapp fixture had switched it off): restore "
                        "the state it found instead (was = gc.isenabled() ... if "
                        "was: gc.enable())")
    timer = _session_gc_timer
    if timer is None or not shiboken6.isValid(timer):
        problems.append("deleted the session's GUI-thread collector timer")
        _session_gc_timer = diagnostics.install_gui_thread_gc()
    else:
        if diagnostics._gc_timer is not timer:
            problems.append("replaced the session's GUI-thread collector timer "
                            "(diagnostics._gc_timer): put the one it found back")
            diagnostics._gc_timer = timer
        if not timer.isActive():
            problems.append("stopped the session's GUI-thread collector timer")
            timer.start()
    if problems:
        pytest.fail("this test " + "; and ".join(problems), pytrace=False)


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


#: Per-computer settings of the Timeline window (ferrodac.ui.timeline GEOMETRY_KEY,
#: SPLIT_KEY), written at every close of a shown Timeline.
_TIMELINE_WINDOW_KEYS = ("timeline/geometry", "timeline/split")


@pytest.fixture(autouse=True)
def _first_open_timeline_window(_isolated_settings):
    """Each test's Timeline opens as on a first run (1100 × 720, the default split):
    the size, place and split an earlier test's Timeline left in the session's
    settings store are removed first, so no test's window depends on test order.
    Only once settings are isolated; never imports Qt into a Qt-free run."""
    if _qsettings_isolated:
        from qtpy.QtCore import QSettings
        s = QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope,
                      "ferroDAC", "ferroDAC")    # = ferrodac.ui._common.app_settings()
        left = [k for k in _TIMELINE_WINDOW_KEYS if s.contains(k)]
        for k in left:
            s.remove(k)
        if left:
            s.sync()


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
    _dispose_windows(reversed(made))


@pytest.fixture(autouse=True)
def _gc_state_unchanged():
    """A test leaves automatic garbage collection on or off as it found it.

    Once the qapp fixture has run, _automatic_gc_stays_off checks the stricter
    rule (collection off, the session's GUI-thread collector running): this one
    covers the runs and tests before that. A test that switched collection back
    on after the qapp fixture let it free QObjects on worker threads and crash a
    LATER test with a segfault (2026-12-16); under pytest-xdist the crash moved to
    whichever test that worker ran next. A change fails here, at the test that
    made it, and the state is put back for the next test."""
    enabled = gc.isenabled()
    yield
    if _gui_thread_gc:
        return                                  # _automatic_gc_stays_off rules
    if gc.isenabled() != enabled:
        if enabled:
            gc.enable()
        else:
            gc.disable()
        pytest.fail("the test changed process-wide garbage collection: automatic "
                    "garbage collection was "
                    + ("switched off" if enabled else "switched back on")
                    + " — restore the previous state", pytrace=False)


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
    _dispose_windows(new)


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
    # What a test has measured (``record_property("measured", "...")``). A print is lost in a
    # parallel run, and some numbers are only to be had from CI's Windows runner.
    measured = [f"{r.nodeid.rpartition('::')[2]}: {text}" for r in terminalreporter.getreports("passed")
                for name, text in getattr(r, "user_properties", ()) if name == "measured"]
    if measured:
        terminalreporter.section("measured")
        for line in sorted(measured):
            terminalreporter.line(line)
    if _strict_skip_hits:
        terminalreporter.section(
            "FERRODAC_STRICT_SKIPS: locked dependencies could not be imported",
            red=True)
        for nodeid, reason in _strict_skip_hits:
            terminalreporter.line(f"{nodeid}: {reason}")
