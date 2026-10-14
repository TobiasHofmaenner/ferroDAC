"""Routed control: what the router may (and may not) write to a device sink.

Bind-time bookkeeping (CG-5): a virtual source with no input panel (a processor
output, a CV detector reading) routed to a device sink used to crash _apply_route
(`None.set_range`), which aborted a layout import and a device rebind half-way. A
restore (layout import, or the device appearing afterwards) re-binds routes WITHOUT
pushing the restored slider/toggle values to the instrument: only an operator's route
writes the input's current value. remove_remote_device used to turn the route sets
into lists, breaking every later set_route / remove_panel.

The reading guard (CG-2): a routed reading that may not drive a control (a failed
read, None, NaN/inf) used to be written straight to the device sink, so a gauge
dropout drove its setpoint to an extreme. Now it writes nothing (the sink HOLDS its
last value, with one warning per episode); a button triggers only ACTION sinks; and a
REMOTE sink gets the canonical value for its kind before anything goes on the wire.

Derived control is live-only (CG-4): a processor output used to be written to its
routed device sink whatever fed the processor, so a parked or playing replay, a scrub
and the go-live re-stream replayed recorded values onto the hardware, and a worker
result landing after the operator parked still wrote. Now only a result computed from
live input, applied while the timeline still follows live, writes; the derived reading
is published either way. In degraded mode (no playback bus) it is written once, not
twice.
"""

import logging
import threading
import time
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


# -- the reading guard: invalid readings never actuate (CG-2) ---------------------

def _enable_sink():
    from ferrodac.ui.workspace import SinkPort
    return SinkPort("psu#enable", "Enable", "bool", "", "PSU", "device",
                    accepts=frozenset({"bool"}), single_bind=True,
                    device_id="psu", sink_id="enable")


def _zero_sink():
    from ferrodac.ui.workspace import SinkPort
    return SinkPort("psu#zero", "Zero", "action", "", "PSU", "device",
                    accepts=frozenset({"action"}), single_bind=True,
                    device_id="psu", sink_id="zero")


def _reading(key, value, status=0):
    from ferrodac.core.reading import Reading
    dev, _, src = key.partition("/")
    return Reading(dev, src, 1.0, value, status)


def test_failed_or_non_finite_readings_never_actuate_routed_sinks(rig):
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()
    dash._sinks["psu#enable"] = _enable_sink()
    dash._routes["gauge/p"] = {"psu#voltage"}
    dash._routes["cv/det1"] = {"psu#enable"}            # a bool CV detector

    dash._on_control_batch([
        _reading("gauge/p", float("nan"), 1),            # a failed device read
        _reading("gauge/p", float("nan"), 0),            # NaN with a good status
        _reading("gauge/p", float("inf"), 0),
        _reading("cv/det1", False, 1),                   # CV on_fail='nan' for a bool
        _reading("gauge/p", None, 0),
    ])
    assert writes == []                                  # the sinks HOLD

    dash._on_control_batch([_reading("gauge/p", 5.0, 0)])
    assert writes == [("psu", "voltage", 5.0)]


def test_offline_gap_never_actuates(rig):
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()
    dash._routes["gauge/p"] = {"psu#voltage"}
    dash._emit_offline_gap("gauge/p")                    # Reading(nan, status 1)
    dash.engine.bus.drain()
    assert writes == []


def test_invalid_reading_warns_once_and_logs_recovery(rig, caplog):
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()
    dash._routes["gauge/p"] = {"psu#voltage"}
    caplog.set_level(logging.INFO, logger="ferrodac.workspace")
    caplog.clear()

    for _ in range(3):
        dash._on_control_batch([_reading("gauge/p", float("nan"), 1)])
    recs = [r for r in caplog.records if r.name == "ferrodac.workspace"]
    assert [r.levelno for r in recs] == [logging.WARNING]   # once per episode
    assert writes == []

    caplog.clear()
    dash._on_control_batch([_reading("gauge/p", 4.0, 0)])
    recs = [r for r in caplog.records if r.name == "ferrodac.workspace"]
    assert [r.levelno for r in recs] == [logging.INFO]      # recovery, once
    assert writes == [("psu", "voltage", 4.0)]


def test_bind_time_push_skips_invalid_input_value(rig):
    from ferrodac.ui.workspace import SourcePort
    dash, writes, _ = rig
    dash._sinks["psu#voltage"] = _voltage_sink()

    def _input(key, value):
        panel = types.SimpleNamespace(current_value=lambda: value,
                                      set_range=lambda *a, **k: None)
        dash._sources[key] = SourcePort(key, key, "float", "V", "input", "virtual",
                                        panel=panel)

    _input("ui/none", None)
    _input("ui/nan", float("nan"))
    _input("ui/ok", 3.0)
    dash.set_route("ui/none", "psu#voltage", True)
    dash.set_route("ui/nan", "psu#voltage", True)
    assert writes == []
    dash.set_route("ui/ok", "psu#voltage", True)
    assert writes == [("psu", "voltage", 3.0)]


def test_button_triggers_only_action_sinks(rig):
    from ferrodac.ui.workspace import SourcePort
    dash, writes, _ = rig
    dash._sinks["psu#enable"] = _enable_sink()
    dash._sinks["psu#zero"] = _zero_sink()
    dash._sources["ui/btn"] = SourcePort("ui/btn", "Go", "action", "", "input",
                                         "virtual")
    dash._routes["ui/btn"] = {"psu#enable", "psu#zero"}
    dash._on_virtual_emit("ui/btn", None)
    assert writes == [("psu", "zero", None)]             # never None into a TOGGLE


def test_remote_route_value_is_canonicalized_before_the_wire(rig, caplog):
    dash, writes, _ = rig
    dash.add_remote_device(
        "r", "Remote PSU", [("v", "V", "float", "V")],
        [Sink(id="en", name="Enable", kind=SinkKind.TOGGLE),
         Sink(id="sp", name="Set V", kind=SinkKind.SETPOINT,
              params=(Param("v", unit="V", minimum=0.0, maximum=30.0),))])
    sent = []
    dash.send_command = lambda uuid, sid, val: sent.append((uuid, sid, val))
    dash._routes["ui/tgl"] = {"r#en"}
    dash._routes["gauge/p"] = {"r#sp"}
    caplog.set_level(logging.INFO, logger="ferrodac.workspace")

    dash._on_control_batch([_reading("ui/tgl", 1.0)])   # a toggle panel publishes 1.0
    assert sent == [("r", "en", True)] and sent[0][2] is True

    sent.clear()
    caplog.clear()
    dash._on_control_batch([_reading("ui/tgl", 0.5)])
    assert sent == []
    recs = [r for r in caplog.records if r.name == "ferrodac.workspace"]
    assert [r.levelno for r in recs] == [logging.WARNING]

    dash._on_control_batch([_reading("gauge/p", 50.0)])
    assert sent == [("r", "sp", 30.0)]                  # clamped to the remote range
    sent.clear()
    dash._on_control_batch([_reading("gauge/p", float("nan"), 1)])
    assert sent == []
    assert writes == []                                  # never the local manager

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


# -- derived control is live-only (CG-4) ---------------------------------------------

class _Gate(Processor):
    """An OFFLOADED float doubler: process() blocks until its gate is set."""
    kind = "cg4_gate"
    label = "Gate"
    accepts = "float"
    id_prefix = "gate"
    requires_gui = False

    def __init__(self, pid, input_key=None, gate=None):
        super().__init__(pid, input_key)
        self.gate = gate

    def outputs(self):
        return [Port(f"gate/{self.id}", "out", "float", "V")]

    def process(self, value):
        self.gate.wait(5.0)
        return {f"gate/{self.id}": 2.0 * float(value)}


@pytest.fixture
def derived_rig(qapp, monkeypatch):
    """make(playback=True) -> (dash, writes, flag): a Dashboard with a playback bus
    (`dash.data_bus`, a Bus nobody drains but the test) unless playback=False
    (degraded mode: the data bus IS the engine), whose is_live() reads flag[0]
    (initially True), and which records every manager.write instead of performing it.
    A _Double processor `dbl1` is fed by gauge/p and its output routed to psu#voltage."""
    from ferrodac.core.bus import Bus
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    monkeypatch.setitem(PROCESSOR_TYPES, _Gate.kind, _Gate)
    made = []

    def make(playback=True):
        engine = Engine()
        engine._timer.stop()                  # the test drains the engine bus itself
        mgr = DeviceManager([], engine=engine, registry=None)
        mgr.active_descriptors = lambda: []
        writes = []
        mgr.write = lambda iid, sid, value=None, silent=False: writes.append(
            (iid, sid, value))
        flag = [True]
        dash = Dashboard(WorkspaceArea(), engine, mgr,
                         data_bus=Bus() if playback else None,
                         is_live=lambda: flag[0])
        made.append(dash)
        dash._sinks["psu#voltage"] = _voltage_sink()
        dash.add_processor(_Double.kind, "gauge/p", pid="dbl1")
        dash.set_route("dbl/dbl1", "psu#voltage", True)
        return dash, writes, flag

    yield make
    for dash in made:
        dash.shutdown()


def _collect(bus, key):
    got = []
    bus.subscribe(lambda batch: got.extend(r.value for r in batch if r.key == key))
    return got


def _drain(bus):
    while bus.drain():
        pass


def _historic(dash, values):
    """The replay controller re-streaming recorded gauge/p readings onto the playback
    bus (a parked / playing window, a scrub, or the go-live re-render)."""
    from ferrodac.core.reading import Reading
    for i, v in enumerate(values):
        dash.data_bus.publish(Reading("gauge", "p", 100.0 + i, float(v)))
    _drain(dash.data_bus)


def test_parked_replay_never_drives_derived_control(derived_rig):
    dash, writes, flag = derived_rig()
    flag[0] = False                                      # parked / playing
    got = _collect(dash.data_bus, "dbl/dbl1")
    _historic(dash, range(5))
    assert writes == []                                  # history never reaches hardware
    assert got == [0.0, 2.0, 4.0, 6.0, 8.0]              # ...but the analysis still runs


@pytest.mark.parametrize("offloaded", [False, True], ids=["inline", "offloaded"])
def test_go_live_restream_never_drives_derived_control(qapp, derived_rig, offloaded):
    """Going live (or a tail-drag while live) re-renders the window through the
    playback bus while is_live() is already True: still history, still no write.
    Because is_live() is True, an offloaded processor runs on the worker, so the
    not-live origin must survive _offload_processor -> _proc_worker -> _derived."""
    dash, writes, flag = derived_rig()
    key = "dbl/dbl1"                                     # inline (requires_gui)
    if offloaded:
        gate = threading.Event()
        gate.set()                                       # never blocks
        dash.add_processor(_Gate.kind, "gauge/p", pid="gate1", gate=gate)
        dash.set_route("dbl/dbl1", "psu#voltage", False)
        dash.set_route("gate/gate1", "psu#voltage", True)
        key = "gate/gate1"
    got = _collect(dash.data_bus, key)
    _historic(dash, range(3))
    if offloaded:
        _pump_until_idle(qapp, dash)
        _drain(dash.data_bus)
        assert got and got[-1] == 4.0                    # conflated; the latest lands
    else:
        assert got == [0.0, 2.0, 4.0]
    assert writes == []


def test_live_input_drives_derived_control(derived_rig):
    """Pins kept behaviour: a live reading still drives its derived control."""
    from ferrodac.core.reading import Reading
    dash, writes, flag = derived_rig()
    dash.engine.publish(Reading("gauge", "p", 1.0, 3.0))
    dash.engine.bus.drain()
    assert writes == [("psu", "voltage", 6.0)]


def _pump_until_idle(qapp, dash, timeout=3.0):
    deadline = time.monotonic() + timeout
    while dash._proc_busy and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert not dash._proc_busy, "processor worker did not finish"
    qapp.processEvents()                                 # deliver the queued result


@pytest.mark.parametrize("park", [True, False], ids=["parked", "still-live"])
def test_worker_result_after_park_does_not_write(qapp, derived_rig, park):
    from ferrodac.core.reading import Reading
    dash, writes, flag = derived_rig()
    gate = threading.Event()
    dash.add_processor(_Gate.kind, "gauge/q", pid="gate1", gate=gate)
    dash.set_route("gate/gate1", "psu#voltage", True)
    got = _collect(dash.data_bus, "gate/gate1")
    dash._on_live_data_batch([Reading("gauge", "q", 1.0, 3.0)])   # offloaded, live
    assert dash._proc_busy == {"gate1"}
    if park:
        flag[0] = False                                  # the operator parks meanwhile
    gate.set()
    _pump_until_idle(qapp, dash)
    _drain(dash.data_bus)
    assert got == [6.0]                                  # published either way
    assert writes == ([] if park else [("psu", "voltage", 6.0)])


def test_chained_processor_keeps_live_origin(derived_rig):
    """A -> B with B routed to the sink: B's input is A's derived reading on the
    playback bus, which carries the live origin of A's input."""
    from ferrodac.core.reading import Reading
    dash, writes, flag = derived_rig()
    dash.set_route("dbl/dbl1", "psu#voltage", False)
    dash.add_processor(_Double.kind, "dbl/dbl1", pid="dbl2")
    dash.set_route("dbl/dbl2", "psu#voltage", True)

    dash.engine.publish(Reading("gauge", "p", 1.0, 1.5))
    dash.engine.bus.drain()
    _drain(dash.data_bus)
    assert writes == [("psu", "voltage", 6.0)]           # 4 * 1.5, from live input

    writes.clear()
    _historic(dash, [2.5])
    assert writes == []                                  # history, two hops down


def test_degraded_mode_writes_derived_control_once(derived_rig):
    """No playback bus: derived readings ride the engine, which _on_control_batch also
    hears. Derived control is _apply_derived's alone, so it is written once."""
    from ferrodac.core.reading import Reading
    dash, writes, flag = derived_rig(playback=False)
    assert dash.data_bus is dash.engine
    dash.engine.publish(Reading("gauge", "p", 1.0, 3.0))
    dash.engine.bus.drain()
    dash.engine.bus.drain()                              # the derived reading's turn
    assert writes == [("psu", "voltage", 6.0)]


def test_parked_derived_control_logs_once_per_pause(derived_rig, caplog):
    from ferrodac.core.reading import Reading
    dash, writes, flag = derived_rig()
    caplog.set_level(logging.INFO, logger="ferrodac.workspace")
    caplog.clear()
    flag[0] = False
    _historic(dash, range(3))
    recs = [r for r in caplog.records if r.name == "ferrodac.workspace"]
    assert [r.levelno for r in recs] == [logging.INFO]   # once, not per reading

    flag[0] = True                                       # live again: the pause ends
    dash.engine.publish(Reading("gauge", "p", 1.0, 3.0))
    dash.engine.bus.drain()
    assert writes == [("psu", "voltage", 6.0)]
    caplog.clear()
    flag[0] = False                                      # a second pause logs again
    _historic(dash, range(2))
    recs = [r for r in caplog.records if r.name == "ferrodac.workspace"]
    assert [r.levelno for r in recs] == [logging.INFO]
