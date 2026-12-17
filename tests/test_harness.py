"""The test harness itself (the repo-root conftest).

- A test that uses a Qt fixture is `ui`-marked before -m selection runs, so the
  Qt-free gates (-m "not ui", incl. the Windows job) never build a QApplication.
- tempfile's default directory points under pytest's basetemp, so ad-hoc
  mkdtemp() dirs are pruned with it instead of piling up in the system temp dir;
  the import-time XDG config dir and session tmp dir are removed at unconfigure.
- FERRODAC_STRICT_SKIPS=1 fails the session when a locked dependency could not be
  imported (pytest.importorskip), so a broken install is not a run of silent skips.

- The app's settings store, the home directory and everything under it are
  redirected into the session tmp dir, and every settings access goes through
  app_settings() so that redirect reaches it on every platform.
"""

import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_ROOT = str(ROOT)                      # the same root, for the isolation checks below

# Fixtures that build or need the QApplication (root conftest + tests/conftest).
QT_FIXTURES = {"qapp", "make_window", "control_surface"}


def _root_conftest(config):
    """The repo-root conftest module as pytest registered it. Importing it by name
    would get whichever conftest pytest imported last (they are all `conftest`)."""
    want = ROOT / "conftest.py"
    for plugin in config.pluginmanager.get_plugins():
        f = getattr(plugin, "__file__", None)
        if f and Path(f).resolve() == want:
            return plugin
    raise LookupError(f"{want} is not a registered plugin")


def test_selected_qt_tests_are_ui_marked(request):
    unmarked = [item.nodeid for item in request.session.items
                if QT_FIXTURES.intersection(getattr(item, "fixturenames", ()))
                and item.get_closest_marker("ui") is None]
    assert not unmarked, f"Qt-fixture tests without the ui marker: {unmarked}"


class _Item:
    """The slice of a pytest Item the collection hook touches."""

    def __init__(self, *fixturenames, marked=False):
        self.fixturenames = list(fixturenames)
        self.marks = [pytest.mark.ui.mark] if marked else []

    def add_marker(self, marker):
        self.marks.append(getattr(marker, "mark", marker))

    def get_closest_marker(self, name):
        return next((m for m in self.marks if m.name == name), None)


def test_collection_hook_ui_marks_every_qt_fixture_user(request):
    hook = _root_conftest(request.config).pytest_collection_modifyitems
    qapp_only = _Item("qapp")
    window = _Item("make_window", "qapp", "tmp_path")
    surface = _Item("control_surface", "make_window", "qapp")
    plain = _Item("tmp_path", "monkeypatch")
    already = _Item("qapp", marked=True)
    hook(items=[qapp_only, window, surface, plain, already])
    for item in (qapp_only, window, surface, already):
        assert [m.name for m in item.marks] == ["ui"]     # marked once, not twice
    assert plain.marks == []


def test_mkdtemp_is_routed_under_basetemp(tmp_path_factory):
    base = tmp_path_factory.getbasetemp().resolve()
    d = Path(tempfile.mkdtemp()).resolve()
    assert d.is_relative_to(base), (d, base)
    fd, f = tempfile.mkstemp()
    os.close(fd)
    assert Path(f).resolve().is_relative_to(base), (f, base)


def test_strict_skip_reason_matcher(request):
    match = _root_conftest(request.config)._locked_import_skip
    # pytest.importorskip's reason, as the report carries it ("Skipped: " prefixed)
    # and bare: locked dependencies (and the committed contract stubs) are flagged
    for mod in ("grpc", "qtpy", "qtpy.QtWebEngineWidgets", "serial", "segno",
                "ferrodac_contract.v1.data_plane_pb2"):
        reason = f"could not import {mod!r}: No module named {mod.split('.')[0]!r}"
        assert match(reason) == mod
        assert match("Skipped: " + reason) == mod
    # the optional (unlocked) module is not
    assert match("could not import 'xarray': No module named 'xarray'") is None
    assert match("Skipped: could not import 'xarray.core': boom") is None
    assert match("could not import 'scipy.optimize': No module named 'scipy'") is None
    # nor are skips that are not import failures: the Windows docs_* e2e skip, a
    # platform skip, a version skip
    assert match("Skipped: the collab relay e2e leaks non-daemon asyncio executor "
                 "threads that hang process exit on the Windows runner; covered on "
                 "Linux") is None
    assert match("Skipped: POSIX only") is None
    assert match("module 'grpc' has __version__ '1.0', required is: '2.0'") is None


_PROBE = textwrap.dedent('''
    import os

    import pytest


    def test_qt(qapp):                      # deselected by -m "not ui"
        pass


    def test_locked_dep_missing():
        with open(os.environ["PROBE_OUT"], "w") as f:
            f.write(os.environ["XDG_CONFIG_HOME"] + "\\n" + os.environ["HOME"])
        pytest.importorskip("ferrodac_probe_missing_dep")


    def test_optional_dep_missing():
        pytest.skip("could not import 'xarray': No module named 'xarray'")


    def test_platform_skip():
        pytest.skip("POSIX only")
''')

_PROBE_MODULE_SKIP = textwrap.dedent('''
    import pytest

    pytest.importorskip("ferrodac_probe_missing_module_level")


    def test_never_collected():
        pass
''')


def _run_pytest(tmp_path, files, *args, strict=False):
    """Run pytest in a subprocess over probe files ({name: source}) in a fresh dir,
    with the root conftest loaded as a plugin (-p conftest); extra pytest args
    first. The repo root leads PYTHONPATH (whatever was there stays after it)."""
    probe = tmp_path / "probe"
    probe.mkdir()
    for name, source in files.items():
        (probe / name).write_text(source)
    env = {k: v for k, v in os.environ.items()
           if k not in ("FERRODAC_STRICT_SKIPS", "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p)
    env["PROBE_OUT"] = str(tmp_path / "xdg.txt")          # what a probe test records
    if strict:
        env["FERRODAC_STRICT_SKIPS"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider",
         "-W", "ignore::pytest.PytestUnknownMarkWarning", *args,
         f"--basetemp={tmp_path / 'bt'}", str(probe)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def _run_probe(tmp_path, strict, *args):
    """The strict-skip probe (two files) under -m "not ui"; returns the process and
    the two dirs the conftest made at import in the process that ran the probe test:
    its XDG config dir and its session tmp dir (HOME's parent). Both are gone once
    that process has ended, or every run (and under -n every worker) leaves them
    behind in the system temp dir."""
    proc = _run_pytest(tmp_path, {"test_probe.py": _PROBE,
                                  "test_probe_module.py": _PROBE_MODULE_SKIP},
                       "-m", "not ui", "-rs", *args, strict=strict)
    out = tmp_path / "xdg.txt"
    xdg, _, home = (out.read_text() if out.exists() else "").partition("\n")
    return proc, xdg, (os.path.dirname(home) if home else "")


def _strict_section(log):
    """The lines of the FERRODAC_STRICT_SKIPS terminal-summary section ('' if none);
    it ends at the next '=====' section rule (the -rs short summary follows it)."""
    lines = log.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith("=") and "FERRODAC_STRICT_SKIPS" in ln), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("=")), len(lines))
    return "\n".join(lines[start + 1:end])


def test_strict_skips_fail_the_session_on_a_locked_import(tmp_path):
    proc, xdg, session = _run_probe(tmp_path, strict=True)
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, log
    assert "1 deselected" in log, log                     # the qapp test, ui-marked
    summary = _strict_section(log)
    assert "ferrodac_probe_missing_dep" in summary, log
    assert "ferrodac_probe_missing_module_level" in summary, log
    assert "xarray" not in summary and "POSIX only" not in summary, log
    assert xdg and not os.path.exists(xdg), log           # XDG dir removed at exit
    assert session and not os.path.exists(session), log   # and the session tmp dir


def test_strict_skips_fail_a_parallel_session_too(tmp_path):
    """CI runs every suite under pytest-xdist: the skips happen in the workers and
    reach the controller as reports, which must still fail the session."""
    pytest.importorskip("xdist")
    proc, xdg, session = _run_probe(tmp_path, True, "-n", "2")
    log = proc.stdout + proc.stderr
    assert "2 workers" in log, log
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, log
    summary = _strict_section(log)
    assert "ferrodac_probe_missing_dep" in summary, log
    assert "ferrodac_probe_missing_module_level" in summary, log
    assert "xarray" not in summary and "POSIX only" not in summary, log
    assert xdg and not os.path.exists(xdg), log           # the worker's, removed
    assert session and not os.path.exists(session), log


def test_without_strict_skips_import_skips_stay_skips(tmp_path):
    proc, xdg, session = _run_probe(tmp_path, strict=False)
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.OK, log
    assert _strict_section(log) == "", log
    assert "1 deselected" in log, log
    assert xdg and not os.path.exists(xdg), log
    assert session and not os.path.exists(session), log


# -- parallel runs: -n schedules with worksteal unless --dist says otherwise -------
# a plugin (-p), so it runs in the controller: the workers' own config always says
# dist "no" (xdist resets it there)
_PROBE_DIST_PLUGIN = textwrap.dedent('''
    import os


    def pytest_configure(config):
        if not hasattr(config, "workerinput"):
            with open(os.environ["PROBE_OUT"], "w") as f:
                f.write(config.getoption("dist"))
''')


@pytest.mark.parametrize("args, want", [(("-n", "2"), "worksteal"),
                                        (("-n", "2", "--dist", "load"), "load"),
                                        ((), "no")])
def test_a_parallel_run_schedules_with_worksteal(tmp_path, args, want):
    """`-n` alone schedules with worksteal (conftest.pytest_cmdline_main): xdist's
    `load` left the doc tests' two minutes on one worker. An explicit --dist wins,
    and a run without -n stays serial."""
    pytest.importorskip("xdist")
    (tmp_path / "probe_dist_plugin.py").write_text(_PROBE_DIST_PLUGIN)
    proc = _run_pytest(tmp_path, {"test_probe_dist.py": "def test_nothing():\n    pass\n"},
                       "-p", "probe_dist_plugin", *args)
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.OK, log
    assert (tmp_path / "xdg.txt").read_text() == want, log


def test_a_parallel_run_logs_no_benchmark_warning_per_worker(tmp_path):
    """pytest-benchmark switches itself off under xdist and says so once in the
    controller and once in every worker: N+1 copies of one warning at the top of
    every parallel log (5 in CI, 15 with -n auto here). The repo's pytest config
    (filterwarnings in pyproject.toml) drops that one message; no test benchmarks."""
    pytest.importorskip("xdist")
    pytest.importorskip("pytest_benchmark")
    env = {k: v for k, v in os.environ.items()
           if k != "PYTEST_ADDOPTS" and not k.startswith("PYTEST_XDIST_")}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", "2",
         f"--basetemp={tmp_path / 'bt'}",
         "tests/test_harness.py::test_mkdtemp_is_routed_under_basetemp"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.OK, log
    assert "2 workers" in log, log
    assert "Benchmarks are automatically disabled" not in log, log


def test_no_test_counts_on_an_xdist_group():
    """`-n` schedules with worksteal (conftest.pytest_cmdline_main), which ignores
    `@pytest.mark.xdist_group`: such a mark would look like it keeps tests together
    (or off other workers) and do nothing."""
    mark = "xdist" + "_group"                    # this file names it, too
    users = sorted(str(f.relative_to(ROOT))
                   for d in (ROOT / "tests", ROOT / "server" / "tests") if d.is_dir()
                   for f in d.rglob("*.py")
                   if f.name != Path(__file__).name
                   and mark in f.read_text(encoding="utf-8", errors="replace"))
    assert not users, (
        f"{users} use {mark}, which `pytest -n` (worksteal) ignores: give the tests "
        "their own marker and run them in a second, serial pass, or switch the "
        "scheduling to --dist loadgroup on purpose (and change this test)")


# -- garbage collection is process-wide: a test leaves it as it found it ----------
_PROBE_GC = textwrap.dedent('''
    import gc


    def test_switches_collection_off():
        gc.disable()


    def test_runs_next():
        assert gc.isenabled()
''')


def test_a_test_that_changes_garbage_collection_errors_and_it_is_put_back(tmp_path):
    """conftest._gc_state_unchanged: a test that leaves automatic garbage collection
    switched differently errors at its own teardown (not a later test crashing on
    it), and the next test starts with the state put back."""
    proc = _run_pytest(tmp_path, {"test_probe_gc.py": _PROBE_GC}, "-rE")
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, log
    assert "2 passed, 1 error" in log, log
    assert "ERROR at teardown of test_switches_collection_off" in log, log
    assert "automatic garbage collection was switched off" in log, log


_PROBE_GUI_GC = textwrap.dedent('''
    from ferrodac import diagnostics


    def test_stops_the_collector(qapp):
        diagnostics._gc_timer.stop()


    def test_runs_next(qapp):
        assert diagnostics._gc_timer is not None and diagnostics._gc_timer.isActive()
''')


@pytest.mark.ui
def test_a_test_that_stops_the_gui_thread_collector_errors_and_it_is_restarted(tmp_path):
    """conftest._check_gui_thread_gc: with automatic collection off (the qapp
    fixture), a test that stops the GUI-thread collector errors at its own
    teardown, and the collector runs again for the next test. Left stopped, the rest
    of that worker would collect nothing at all, and nothing would say so."""
    proc = _run_pytest(tmp_path, {"test_probe_gui_gc.py": _PROBE_GUI_GC}, "-rE")
    log = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, log
    assert "2 passed, 1 error" in log, log
    assert "ERROR at teardown of test_stops_the_collector" in log, log
    assert "stopped the session's GUI-thread collector timer" in log, log


# -- isolation of settings and home (STQ-16) -------------------------------------
def _under(path, root) -> bool:
    p = os.path.normcase(os.path.realpath(str(path)))
    r = os.path.normcase(os.path.realpath(str(root)))
    return os.path.commonpath([p, r]) == r


@pytest.mark.ui
def test_settings_are_isolated(qapp, session_tmp):
    """app_settings() resolves to an INI file under the session tmp dir, and a value
    written through it lands there."""
    from qtpy.QtCore import QSettings

    from ferrodac.ui._common import app_settings
    s = app_settings()
    assert s.format() == QSettings.Format.IniFormat
    assert s.scope() == QSettings.Scope.UserScope
    assert (s.organizationName(), s.applicationName()) == ("ferroDAC", "ferroDAC")
    assert _under(s.fileName(), session_tmp), s.fileName()
    try:
        s.setValue("harness/probe", "isolated")
        s.sync()
        assert s.status() == QSettings.Status.NoError
        assert os.path.isfile(s.fileName())
        assert app_settings().value("harness/probe", "", type=str) == "isolated"
    finally:
        s.remove("harness/probe")
        s.sync()


def test_library_cache_is_isolated(session_tmp):
    """The spectral-library cache (~/Documents/ferroDAC/library, created when the
    module is imported) lives under the session's tmp HOME, not the real one."""
    home = os.path.expanduser("~")
    assert _under(home, session_tmp), home
    assert os.environ.get("HOME") == os.environ.get("USERPROFILE") == home
    from ferrodac.analysis import library
    assert _under(library._cache_dir(), home), library._cache_dir()


# A QSettings built straight from the organisation/application names (or with no
# arguments, which uses the application's own names) ignores
# QSettings.setDefaultFormat and always opens the native store, so the harness
# cannot redirect it.
_DIRECT = re.compile(r"""\bQSettings\s*\(\s*(?:["']ferroDAC["']|\))""")


def _py_files(*tops):
    for top in tops:
        for dirpath, dirnames, filenames in os.walk(os.path.join(_ROOT, top)):
            dirnames[:] = [d for d in dirnames
                           if d not in ("node_modules", "__pycache__")]
            for fn in filenames:
                if fn.endswith(".py"):
                    yield os.path.join(dirpath, fn)


def test_no_direct_qsettings_construction():
    """Every settings access goes through ferrodac.ui._common.app_settings(); no
    module (and no test) builds QSettings from the names directly."""
    allowed = {os.path.join(_ROOT, "ferrodac", "ui", "_common.py"),
               os.path.abspath(__file__)}
    hits = []
    for path in [*_py_files("ferrodac", "tests"), os.path.join(_ROOT, "conftest.py")]:
        if path in allowed:
            continue
        with open(path, encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if _DIRECT.search(line):
                    hits.append(f"{os.path.relpath(path, _ROOT)}:{n}: {line.strip()}")
    assert not hits, "build settings with app_settings():\n" + "\n".join(hits)
