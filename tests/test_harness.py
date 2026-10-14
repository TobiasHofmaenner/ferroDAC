"""The test harness keeps a run off the developer's real machine state: the app's
settings store, the home directory and everything under it (Documents, the
spectral-library cache) are redirected into the session tmp dir by the root
conftest, and every settings access goes through app_settings() so that redirect
reaches it on every platform (a QSettings built from the organisation/application
names alone always opens the native store: the Windows registry, the macOS plist)."""
import os
import re

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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
