"""A bad layout entry never aborts a restore or truncates the saved layout (SP-6).

An unknown processor kind (a layout from a newer build, a missing plugin), a
processor whose saved state its class rejects, or any other entry that fails to
restore is contained PER ENTRY by Dashboard.import_layout: it is logged, recorded
in restore_problems(), kept verbatim in the exported layout, and every later entry
(processors, routes) still restores. Anything that still escapes import_layout is
caught by MainWindow.open_session, which first copies the saved file aside
(``<path>.restore-failed-<stamp>``) and still requests the saved devices, so the
following autosave cannot silently replace the only good copy. Switching projects
goes through the same containment and reporting (both the working-session and the
named-layout branch), so _switch_project never raises and its 'Project: …' notice
does not hide the warning.

Offscreen Qt, a real MainWindow (the same construction as test_ui_smoke).
"""

import glob
import json
import os
import tempfile

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui

_CHART = {"id": "chart-9", "kind": "chart", "title": "Chart 9"}
_FOREIGN = {"kind": "no_such_kind", "id": "x1", "input": None, "state": {}}


def _mainwindow(qapp):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.ui.app import MainWindow
    d = tempfile.mkdtemp()
    MainWindow._app_dir = lambda self, _d=d: _d     # isolate store/projects/tags/etc.
    engine = Engine()
    manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
    return MainWindow(manager, engine)


def test_unknown_processor_kind_does_not_abort_restore(qapp):
    w = _mainwindow(qapp)
    try:
        w.dashboard.import_layout({
            "panels": [dict(_CHART)],
            "processors": [dict(_FOREIGN)],
            "routes": {"dev/a": ["chart-9"]},
        })
        assert w.dashboard.panel("chart-9") is not None
        assert "chart-9" in w.dashboard._routes["dev/a"]       # later routes restored
        problems = w.dashboard.restore_problems()
        assert any("no_such_kind" in p and "x1" in p for p in problems), problems
        out = w.dashboard.export_layout()
        assert _FOREIGN in out["processors"]                   # round-trips unchanged
        assert out["routes"]["dev/a"] == ["chart-9"]
        # a later clean import starts with a clean problem list
        w.dashboard.import_layout({"panels": [dict(_CHART)]})
        assert w.dashboard.restore_problems() == []
    finally:
        w.close()


def test_processor_bad_state_is_contained(qapp):
    from ferrodac.analysis.processor import PROCESSOR_TYPES, Port, Processor

    class _NoKwargs(Processor):
        kind = "test_sp6_nokwargs"
        label = "No kwargs"
        accepts = "trace"
        id_prefix = "nk"

        def __init__(self, pid, input_key=None):       # takes NO config kwargs
            super().__init__(pid, input_key)

        def outputs(self):
            return [Port(f"nk/{self.id}", "nk", "float")]

        def process(self, value):
            return {}

    w = _mainwindow(qapp)
    PROCESSOR_TYPES[_NoKwargs.kind] = _NoKwargs
    try:
        bad = {"kind": _NoKwargs.kind, "id": "nk1", "input": None,
               "state": {"bogus": 1}}
        good = {"kind": "cursor", "id": "cur3", "input": None,
                "state": {"mz": 18.0, "name": "H2O", "mode": "peak", "width": 1.0}}
        w.dashboard.import_layout({
            "panels": [dict(_CHART)],
            "processors": [dict(bad), dict(good)],
            "routes": {"dev/a": ["chart-9"], "cur/cur3": ["chart-9"]},
        })
        assert "nk1" not in w.dashboard._processors            # its __init__ refused
        assert "cur3" in w.dashboard._processors               # a later one restored
        assert "chart-9" in w.dashboard._routes["dev/a"]        # later routes restored
        assert "chart-9" in w.dashboard._routes["cur/cur3"]
        assert any("nk1" in p for p in w.dashboard.restore_problems())
        out = w.dashboard.export_layout()
        assert bad in out["processors"]                        # kept verbatim
        assert [p["id"] for p in out["processors"]].count("nk1") == 1
    finally:
        PROCESSOR_TYPES.pop(_NoKwargs.kind, None)
        w.close()


def test_restore_then_autosave_keeps_unknown_processor(qapp):
    from ferrodac.devices.fake import FakePowerSupply
    w = _mainwindow(qapp)
    try:
        # a saved device that is present (available, not yet active): only the
        # restore's request_devices makes it active, so only then is it re-saved
        dev = FakePowerSupply.discover()[0]
        w.manager._available[dev.instance_id] = dev
        uid = "5b0f3c8e-6a1d-4c55-9a8e-0d2c7f1e9a01"
        devices = [{"uuid": uid, "driver": dev.fingerprint.driver,
                    "hardware_id": dev.fingerprint.hardware_id,
                    "friendly": dev.name, "options": {}, "rate_hz": None,
                    "sink_values": {}}]
        path = w._working_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "devices": devices, "dock": {},
                       "layout": {"panels": [dict(_CHART)],
                                  "processors": [dict(_FOREIGN)],
                                  "routes": {"dev/a": ["chart-9"]}}}, fh)

        w.setUpdatesEnabled(False)                  # as _init_session_persistence does
        w._restore_and_enable_autosave()
        assert w.updatesEnabled() is True
        assert w._autosave_on is True
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg and "no_such_kind" in msg, msg

        w._do_autosave()
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert _FOREIGN in saved["layout"]["processors"]
        assert saved["layout"]["routes"]["dev/a"] == ["chart-9"]
        assert [d["uuid"] for d in saved["devices"]] == [uid]
    finally:
        w.close()


def test_open_session_unexpected_failure_quarantines_and_requests_devices(
        qapp, monkeypatch):
    w = _mainwindow(qapp)
    try:
        path = os.path.join(tempfile.mkdtemp(), "sess.json")
        devices = [{"uuid": "9d6c1a2b-3e4f-4a5b-8c7d-112233445566",
                    "driver": "fake_psu", "hardware_id": "SIM-PSU-0001",
                    "friendly": "PSU", "options": {}, "rate_hz": None,
                    "sink_values": {}}]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "devices": devices,
                       "layout": {"panels": [dict(_CHART)]}}, fh)
        with open(path, "rb") as fh:
            original = fh.read()

        def boom(*_a, **_k):
            raise RuntimeError("unexpected import failure")

        requested = []
        monkeypatch.setattr(w.dashboard, "import_layout", boom)
        monkeypatch.setattr(w.manager, "request_devices",
                            lambda entries: requested.append(list(entries)))

        w.open_session(path)                        # must not raise

        copies = glob.glob(path + ".restore-failed-*")
        assert len(copies) == 1, copies
        with open(copies[0], "rb") as fh:
            assert fh.read() == original            # byte-identical quarantine copy
        assert requested == [devices]               # the devices are still requested
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg, msg
        assert os.path.basename(copies[0]) in msg

        w.open_session(path)                        # a second failure keeps BOTH copies
        assert len(glob.glob(path + ".restore-failed-*")) == 2
    finally:
        w.close()


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


def test_switch_project_keeps_restore_warning_visible(qapp):
    """Switching into a project whose working session has a problem keeps the
    warning in the status bar: the 'Project: …' notice must not replace it."""
    w = _mainwindow(qapp)
    try:
        p = w._project_mgr.track(tempfile.mkdtemp(), "Exp")
        _write_json(p.working_path, {
            "version": 1, "devices": [], "dock": {},
            "layout": {"panels": [dict(_CHART)], "processors": [dict(_FOREIGN)],
                       "routes": {"dev/a": ["chart-9"]}}})
        w._switch_project(p.id)
        assert w._project_mgr.active.id == p.id
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg and "no_such_kind" in msg, msg
        assert "Exp" in msg                                     # still names the project
        assert _FOREIGN in w.dashboard.export_layout()["processors"]
    finally:
        w.close()


def test_switch_project_named_layout_problems_are_reported(qapp):
    """The named-layout branch (no working session yet) reports restore problems
    the same way open_session does."""
    w = _mainwindow(qapp)
    try:
        p = w._project_mgr.track(tempfile.mkdtemp(), "Named")
        path = p.layout_path("Alpha")
        _write_json(path, {"layout": {"panels": [dict(_CHART)],
                                      "processors": [dict(_FOREIGN)],
                                      "routes": {"dev/a": ["chart-9"]}}})
        w._switch_project(p.id)
        assert w._active_layout_path == path
        assert "chart-9" in w.dashboard._routes["dev/a"]
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg and "no_such_kind" in msg, msg
    finally:
        w.close()


def test_switch_project_named_layout_failure_is_contained(qapp):
    """An import_layout failure on the named-layout branch never escapes
    _switch_project: the file is quarantined, the layout still becomes the live
    one, and the warning is shown."""
    w = _mainwindow(qapp)
    try:
        p = w._project_mgr.track(tempfile.mkdtemp(), "Broken")
        path = p.layout_path("Alpha")
        _write_json(path, {"layout": {"panels": [dict(_CHART)],
                                      "processors": "oops"}})   # not a list of dicts
        with open(path, "rb") as fh:
            original = fh.read()

        w._switch_project(p.id)                     # must not raise

        assert w._project_mgr.active.id == p.id
        assert w._active_layout_path == path
        copies = glob.glob(path + ".restore-failed-*")
        assert len(copies) == 1, copies
        with open(copies[0], "rb") as fh:
            assert fh.read() == original            # byte-identical quarantine copy
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg, msg
        assert os.path.basename(copies[0]) in msg
    finally:
        w.close()


def test_switch_project_named_layout_unexpected_import_error(qapp, monkeypatch):
    w = _mainwindow(qapp)
    try:
        p = w._project_mgr.track(tempfile.mkdtemp(), "Raises")
        path = p.layout_path("Alpha")
        _write_json(path, {"layout": {"panels": [dict(_CHART)]}})

        def boom(*_a, **_k):
            raise RuntimeError("unexpected import failure")

        monkeypatch.setattr(w.dashboard, "import_layout", boom)
        w._switch_project(p.id)                     # must not raise
        assert w._active_layout_path == path
        msg = w.statusBar().currentMessage()
        assert "Layout restored with problems" in msg, msg
        assert "unexpected import failure" in msg, msg
        assert len(glob.glob(path + ".restore-failed-*")) == 1
    finally:
        w.close()


def test_switch_project_non_object_working_session_does_not_raise(qapp):
    """A working.json that is valid JSON but not a session object is reported as
    unreadable instead of raising out of open_session into _switch_project."""
    w = _mainwindow(qapp)
    try:
        p = w._project_mgr.track(tempfile.mkdtemp(), "ListFile")
        _write_json(p.working_path, [])
        assert w.open_session(p.working_path) != []           # a problem, not a raise
        w._switch_project(p.id)                                # must not raise
        # nothing was restored (the dashboard still holds the previous project's
        # panels), so no named layout is bound as the autosave target (SP-3)
        assert w._active_layout_path is None
        msg = w.statusBar().currentMessage()
        assert "could not open working.json" in msg, msg
    finally:
        w.close()
