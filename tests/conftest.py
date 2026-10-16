"""Shared fixtures for control-surface verb tests, plus an autouse reset of the
``errors.report`` counters.

`control_surface` builds ferrodac.ui.appcontrol.build_control_surface against a REAL
offscreen MainWindow (built by the root conftest's make_window factory), so a
dispatched verb exercises the true method signatures + JSON-serialization path — not a
hand-rolled fake that could re-encode a contract wrongly (the class of bug this batch
was built to avoid).
"""

import types

import pytest


@pytest.fixture(autouse=True)
def _fresh_report_counts():
    """``errors.report`` rate-limits per (where, key) for the life of the process,
    so a test asserting on its records would depend on which tests ran first.
    Every test starts with the counters empty."""
    from ferrodac.core.errors import _reset_counts
    _reset_counts()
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
