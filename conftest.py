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
"""

import gc
import os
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
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="ferrodac-test-xdg-")

# Isolate the home directory the same way: os.path.expanduser("~") reads HOME on
# POSIX and USERPROFILE on Windows, and the code under test writes below it (the
# spectral-library cache ~/Documents/ferroDAC/library is created when
# ferrodac.analysis.library is imported; the extensions root and the Documents
# fallbacks resolve there). Set before any ferrodac import.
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
            w.close()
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
