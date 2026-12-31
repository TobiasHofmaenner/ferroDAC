"""Shared fixtures for control-surface verb tests, plus an autouse reset of the
``errors.report`` counters, an autouse zero of the serial arbiter's close settle,
and an autouse guard that keeps every test off the real serial instrument ports.

`control_surface` builds ferrodac.ui.appcontrol.build_control_surface against a REAL
offscreen MainWindow (built by the root conftest's make_window factory), so a
dispatched verb exercises the true method signatures + JSON-serialization path — not a
hand-rolled fake that could re-encode a contract wrongly (the class of bug this batch
was built to avoid).
"""

import os
import re
import sys
import types

import pytest


# -- opt-in harnesses: the mixed fleet and the fidelity measurement (PR 16) --------
# Each of their tests starts ferroDAC benches in processes of their own (released
# versions among them, extracted from git), so they take minutes and need the
# release tags: they run only when asked for, by naming the marker in -m (-m fleet,
# -m "fleet or fidelity") or with FERRODAC_FLEET=1 / FERRODAC_FIDELITY=1, and never
# on Windows (tests/harness/optin.py says why). CI runs both in their own job on
# Linux (.github/workflows/tests.yml); the other jobs skip them.
def pytest_collection_modifyitems(config, items):
    from tests.harness import optin
    expr = config.getoption("-m", default="") or ""
    for marker in optin.OPT_IN:
        reason = optin.skip_reason(marker, expr, os.environ, sys.platform)
        if not reason:
            continue
        skip = pytest.mark.skip(reason=reason)
        for item in items:
            if item.get_closest_marker(marker) is not None:
                item.add_marker(skip)


@pytest.fixture(autouse=True)
def _fresh_report_counts():
    """``errors.report`` rate-limits per (where, key) for the life of the process,
    so a test asserting on its records would depend on which tests ran first.
    Every test starts with the counters empty."""
    from ferrodac.core.errors import _reset_counts
    _reset_counts()
    yield


@pytest.fixture(autouse=True)
def _no_serial_close_settle(monkeypatch):
    """The serial arbiter keeps a closed port claimed CLOSE_SETTLE_S (0.1 s, real time)
    before releasing it, after every probe and every device disconnect. The driver
    tests probe and disconnect hundreds of times against fakes that need no settling:
    zero it. Tests of the settle itself set it back."""
    from ferrodac.core import serial_arbiter
    monkeypatch.setattr(serial_arbiter, "CLOSE_SETTLE_S", 0.0)
    yield


@pytest.fixture(autouse=True)
def _no_sure_finds():
    """The serial arbiter remembers for the life of the process on which port an
    instrument was found for sure, and keeps the other drivers off it. The driver tests
    all use the same few port names: every test starts with none found."""
    from ferrodac.core import serial_arbiter
    serial_arbiter._found.clear()
    serial_arbiter._adapters.clear()
    yield


# Real instrument ports: never touched by a test. The machines tests run on have real
# instruments plugged in (2026-12-16: test runs probed a Keithley 6221 and an LSA3.1
# on the dev box during a calibration, flooding the 6221 with -101/803 errors, and
# held their ports so other tools could not open them). Device discovery enumerates
# ports through serial.tools.list_ports.comports() (serial_arbiter, tpg256a, qms200,
# modbus_temp, lsc): it sees none here. A test that needs ports patches comports
# itself (its monkeypatch runs after this one) or opens a pty / loop:// / socket://.
_REAL_PORT = re.compile(r"^(/dev/tty(USB|ACM|S|AMA|XRUSB)\d+|/dev/serial/|/dev/cu\.|COM\d+$)",
                        re.IGNORECASE)


@pytest.fixture(autouse=True)
def _no_real_serial_ports(monkeypatch):
    """No test enumerates or opens a real serial instrument port (see above), and no
    Python process it starts does: those inherit PYTHONPATH (tests/portguard)."""
    guard = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portguard")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        p for p in (guard, os.environ.get("PYTHONPATH")) if p))
    try:
        import serial
        import serial.tools.list_ports as list_ports
    except ImportError:                          # no pyserial: nothing to guard
        yield
        return
    monkeypatch.setattr(list_ports, "comports", lambda *a, **k: [])
    real_open = serial.Serial.open

    def guarded_open(self, *a, **k):
        port = str(getattr(self, "port", "") or "")
        if _REAL_PORT.match(port):
            raise serial.SerialException(
                f"tests never open a real instrument port ({port}); use a pty, "
                "loop:// or a fake")
        return real_open(self, *a, **k)

    monkeypatch.setattr(serial.Serial, "open", guarded_open)
    yield

@pytest.fixture
def control_surface(make_window):
    """(window, surface): a real MainWindow + a ControlSurface built on it, ready to
    `surface.dispatch(...)`.

    The surface is built with a SYNCHRONOUS GuiBridge shim so gui()-wrapped handlers
    run inline on the test (== GUI) thread AND propagate exceptions — the real
    post_and_wait would deadlock when called from the GUI thread. The window keeps its
    real GuiBridge; only the surface's gui() closure captures the shim.
    """
    from ferrodac.ui.appcontrol import build_control_surface

    w = make_window()                                    # isolated app dir; disposed

    real_bridge = w._gui_bridge
    w._gui_bridge = types.SimpleNamespace(post_and_wait=lambda fn, **kw: fn())
    surface = build_control_surface(w)                   # captures the sync shim
    w._gui_bridge = real_bridge                          # window keeps the real one
    try:
        yield w, surface
    finally:
        w.close()
