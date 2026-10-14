"""Routed control: what the router may (and may not) write to a device sink.

Bind-time bookkeeping (CG-5): a virtual source with no input panel (a processor
output, a CV detector reading) routed to a device sink used to crash _apply_route
(`None.set_range`), which aborted a layout import and a device rebind half-way. A
restore (layout import, or the device appearing afterwards) re-binds routes WITHOUT
pushing the restored slider/toggle values to the instrument: only an operator's route
writes the input's current value. remove_remote_device used to turn the route sets
into lists, breaking every later set_route / remove_panel.
"""

import types

import pytest

from ferrodac.analysis import PROCESSOR_TYPES
from ferrodac.analysis.processor import Port, Processor
from ferrodac.core.device import Param, Sink, SinkKind, Source


class _Double(Processor):
    """A float processor whose single output is `dbl/<id>`."""
    kind = "cg5_double"
    label = "Double"
    accepts = "float"
    id_prefix = "dbl"
    requires_gui = True

    def outputs(self):
        return [Port(f"dbl/{self.id}", "out", "float", "V")]

    def process(self, value):
        return {f"dbl/{self.id}": 2.0 * float(value)}


def _psu_descriptor():
    return types.SimpleNamespace(
        uuid="psu", instance_id="psu", name="PSU",
        sources=[Source(id="v", name="V", unit="V")],
        sinks=[Sink(id="voltage", name="Set V", kind=SinkKind.SETPOINT,
                    params=(Param("v", unit="V", minimum=0.0, maximum=30.0),)),
               Sink(id="enable", name="Enable", kind=SinkKind.TOGGLE)])


@pytest.fixture
def rig(qapp, monkeypatch):
    """(dash, writes, devices): a Dashboard whose manager reports `devices` (mutable,
    initially empty) as active and records every write instead of performing it."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    devices = []
    mgr.active_descriptors = lambda: list(devices)
    writes = []
    mgr.write = lambda iid, sid, value=None, silent=False: writes.append((iid, sid, value))
    dash = Dashboard(WorkspaceArea(), engine, mgr)
    yield dash, writes, devices
    dash.shutdown()


def _voltage_sink():
    from ferrodac.ui.workspace import SinkPort
    return SinkPort("psu#voltage", "Set V", "float", "V", "PSU", "device",
                    accepts=frozenset({"float"}), single_bind=True,
                    device_id="psu", sink_id="voltage", smin=0.0, smax=30.0)


# -- panel-less virtual sources --------------------------------------------------

def test_processor_output_routes_to_device_sink_without_raising(rig):
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()
    pid = dash.add_processor(_Double.kind, pid="dbl1")
    assert dash._sources["dbl/dbl1"].panel is None          # a panel-less virtual source
    dash.set_route(f"dbl/{pid}", "psu#voltage", True)
    assert dash.routed("dbl/dbl1") == {"psu#voltage"}
    assert writes == []                                      # nothing pushed at bind time


def test_cv_detector_port_routes_to_device_sink_without_raising(rig):
    from ferrodac.ui.workspace import SourcePort
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()
    # hand-built (not add_detector) so no CVRunner thread starts
    dash._sources["cv/det1"] = SourcePort("cv/det1", "Reading", "float", "", "CV",
                                          "virtual")
    dash.set_route("cv/det1", "psu#voltage", True)
    assert dash.routed("cv/det1") == {"psu#voltage"}
    assert writes == []


def test_import_layout_restores_every_route_with_a_processor_to_device_route(rig):
    dash, writes, devices = rig
    devices.append(_psu_descriptor())
    dash._rebuild_device_ports()
    dash.import_layout({
        "panels": [{"id": "chart-1", "kind": "chart", "title": "Chart"}],
        "processors": [{"kind": _Double.kind, "id": "dbl1", "input": None,
                        "state": {}}],
        # the processor->device route comes FIRST: it used to abort the import here
        "routes": {"dbl/dbl1": ["psu#voltage"], "psu/v": ["chart-1"]},
    })
    assert dash.routed("dbl/dbl1") == {"psu#voltage"}
    assert dash.routed("psu/v") == {"chart-1"}
    assert "psu/v" in dash.panel("chart-1").curve_keys()     # the chart got its source
    assert writes == []


def test_device_return_rebinds_with_a_processor_route(rig):
    dash, writes, devices = rig
    dash.add_processor(_Double.kind, pid="dbl1")
    dash.set_route("dbl/dbl1", "psu#voltage", True)         # device absent -> intent
    assert "psu#voltage" not in dash._sinks
    devices.append(_psu_descriptor())                       # the PSU appears
    dash._rebuild_device_ports()
    assert dash._sinks["psu#voltage"].online
    assert "psu/v" in dash._sources and "psu/v" in dash._routes   # source tracked
    assert dash.routed("dbl/dbl1") == {"psu#voltage"}
    assert writes == []


# -- restore re-binds without actuating (SP-2 restore decision, resolution A1) ----

def _slider_toggle_layout():
    return {
        "panels": [
            {"id": "slider-1", "kind": "slider", "title": "Volts",
             "state": {"pos": 240, "min": 0.0, "max": 30.0, "step": 0.1, "unit": "V"}},
            {"id": "toggle-1", "kind": "toggle", "title": "Out",
             "state": {"on": True, "label": "On"}},
        ],
        "routes": {"ui/slider-1": ["psu#voltage"], "ui/toggle-1": ["psu#enable"]},
    }


def test_import_layout_restores_input_values_without_writing_them(rig):
    dash, writes, devices = rig
    devices.append(_psu_descriptor())                       # device already active
    dash._rebuild_device_ports()
    dash.import_layout(_slider_toggle_layout())
    assert dash.routed("ui/slider-1") == {"psu#voltage"}
    assert dash.routed("ui/toggle-1") == {"psu#enable"}
    assert dash.panel("slider-1").current_value() == pytest.approx(24.0)  # widget restored
    assert dash.panel("toggle-1").current_value() is True
    assert writes == []                                     # ...but never written


def test_device_appearing_after_restore_is_not_actuated(rig):
    dash, writes, devices = rig
    dash.import_layout(_slider_toggle_layout())             # devices not up yet
    devices.append(_psu_descriptor())                       # request_devices resolves
    dash._rebuild_device_ports()
    assert dash._sinks["psu#voltage"].online and dash._sinks["psu#enable"].online
    assert dash.routed("ui/slider-1") == {"psu#voltage"}
    assert writes == []


def test_device_rebind_still_offers_its_range_to_a_pristine_slider(rig):
    dash, writes, devices = rig
    pid = dash.add_panel("slider")
    dash.set_route(f"ui/{pid}", "psu#voltage", True)        # device absent -> intent
    devices.append(_psu_descriptor())
    dash._rebuild_device_ports()
    assert dash.panel(pid)._max == 30.0 and dash.panel(pid)._unit == "V"
    assert writes == []


def test_operator_route_pushes_the_input_value(rig):
    """Pins kept behaviour: an operator's route writes the input's current value."""
    dash, writes, devices = rig
    devices.append(_psu_descriptor())
    dash._rebuild_device_ports()
    pid = dash.add_panel("toggle")
    dash.panel(pid).set_state({"on": True})
    dash.set_route(f"ui/{pid}", "psu#enable", True)
    assert writes == [("psu", "enable", True)]


# -- remove_remote_device keeps the route containers sets -------------------------

def test_remove_remote_device_keeps_route_sets(rig):
    from ferrodac.ui.workspace import SourcePort
    dash, writes, _ = rig
    dash._sources["gauge/p"] = SourcePort("gauge/p", "p", "float", "", "Gauge", "device")
    dash._sinks["psu#voltage"] = _voltage_sink()
    dash.add_remote_device("r", "R", [("x", "X", "float", "")],
                           [Sink(id="sp", name="SP", kind=SinkKind.SETPOINT)])
    dash.set_route("gauge/p", "r#sp", True)
    chart = dash.add_panel("chart")
    dash.set_route("gauge/p", chart, True)

    dash.remove_remote_device("r")
    assert all(isinstance(v, set) for v in dash._routes.values())
    assert dash.routed("gauge/p") == {chart}                # only the remote route went

    dash.set_route("gauge/p", "psu#voltage", True)          # 'list' has no .add
    assert dash.routed("gauge/p") == {chart, "psu#voltage"}
    dash.remove_panel(chart)                                # 'list' has no .discard
    assert dash.routed("gauge/p") == {"psu#voltage"}


# -- the config dialog's setpoint entry (CG-3) --------------------------------------

def test_config_dialog_rejects_non_finite_setpoint(qapp):
    """The local ConfigDialog only writes a finite setpoint: 'nan' parses as a float and
    used to reach manager.write. It now writes nothing and flags the edit."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.devices.fake import FakePowerSupply
    from ferrodac.ui.docks import ConfigDialog

    mgr = DeviceManager([], engine=Engine(), registry=None)
    dev = FakePowerSupply.discover()[0]
    mgr._active[dev.instance_id] = dev
    writes = []
    mgr.write = lambda iid, sid, value=None, silent=False: writes.append((iid, sid, value))
    dlg = ConfigDialog(mgr, dev.instance_id)
    try:
        edit = dlg._setpoint_edits["voltage"]
        edit.setText("nan")
        edit.returnPressed.emit()
        assert writes == []
        assert edit.property("invalid") is True

        edit.setText("12")
        edit.returnPressed.emit()
        assert writes == [("sim:psu:1", "voltage", 12.0)]
        assert edit.property("invalid") is False
    finally:
        dlg.close()
