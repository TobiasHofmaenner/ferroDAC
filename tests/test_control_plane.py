"""Control plane (DESIGN §5.3) — the viewer's surfacing leg.

The transport (viewer→hub→agent Command/Ack + readback) is covered end-to-end over
real gRPC by server/tests/control_e2e.py. Here we test the VIEWER side in isolation:
a hub device's sinks convert to app Sinks, become writable ports on the Dashboard,
and their writes route over the wire via send_command — never the local manager.
"""

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac_contract.v1 import data_plane_pb2 as pb   # noqa: E402
from ferrodac.core.device import SinkKind                # noqa: E402
from ferrodac.net import convert                         # noqa: E402


def test_sink_from_proto_roundtrips_every_kind():
    sp = pb.SinkPort(id="voltage", name="Set Voltage", kind=pb.SETPOINT, unit="V")
    sp.min, sp.max = 0.0, 30.0
    s = convert.sink_from_proto(sp)
    assert s.id == "voltage" and s.kind is SinkKind.SETPOINT
    assert s.params[0].unit == "V"
    assert s.params[0].minimum == 0.0 and s.params[0].maximum == 30.0

    e = convert.sink_from_proto(pb.SinkPort(id="det", name="Detector", kind=pb.ENUM,
                                            options=["FC", "SEM"]))
    assert e.kind is SinkKind.ENUM and tuple(e.params[0].options) == ("FC", "SEM")

    t = convert.sink_from_proto(pb.SinkPort(id="en", name="Enable", kind=pb.TOGGLE))
    assert t.kind is SinkKind.TOGGLE and t.params == ()   # no range → no param

    a = convert.sink_from_proto(pb.SinkPort(id="zero", name="Zero", kind=pb.ACTION))
    assert a.kind is SinkKind.ACTION

    # CURRENT value (readback) travels so the remote config UI shows real state, not a
    # default — a TOGGLE that is ON must come back True (the reported-HV-off bug).
    on = pb.SinkPort(id="hv", name="HV", kind=pb.TOGGLE)
    on.boolean = True
    assert convert.sink_from_proto(on).value is True
    off = pb.SinkPort(id="hv", name="HV", kind=pb.TOGGLE)
    off.boolean = False
    assert convert.sink_from_proto(off).value is False    # off ≠ unknown
    setp = pb.SinkPort(id="v", name="V", kind=pb.SETPOINT)
    setp.scalar = 12.0
    assert convert.sink_from_proto(setp).value == 12.0
    assert convert.sink_from_proto(pb.SinkPort(id="v", name="V",
                                               kind=pb.SETPOINT)).value is None  # unset


def test_option_to_from_proto_and_secrets_are_stripped():
    from ferrodac.core.device import Option
    # choice + text round-trip
    o = Option(key="mode", name="Mode", kind="choice", value="slow",
               choices=(("fast", "Fast"), ("slow", "Slow")))
    p = convert._option_to_proto(o)
    assert p.value == "slow" and {c.value for c in p.choices} == {"fast", "slow"}
    back = convert.option_from_proto(p)
    assert back.kind == "choice" and back.value == "slow"
    assert back.choices == (("fast", "Fast"), ("slow", "Slow"))
    # a SECRET's current value NEVER goes on the wire (settable, not readable)
    sec = convert._option_to_proto(Option(key="auth", name="Key", kind="secret",
                                          value="hunter2"))
    assert sec.value == "" and convert.option_from_proto(sec).value is None


def test_remote_control_dialog_live_refreshes_on_reannounce(qapp):
    """An open remote config dialog reflects the device's new state when it re-announces
    (a command from elsewhere, or an external change the driver reads back) — the HV
    toggle ticks without the user reopening the dialog, and without re-sending."""
    from qtpy.QtCore import QObject, Signal
    from qtpy.QtWidgets import QCheckBox
    from ferrodac.core.device import Sink
    from ferrodac.ui.docks import RemoteControlDialog

    class _FakeDash(QObject):
        ports_changed = Signal()

        def __init__(self):
            super().__init__()
            self._sinks = []

        def remote_sinks(self, uuid):
            return list(self._sinks)

        def remote_options(self, uuid):
            return []

    dash = _FakeDash()
    sent = []
    dlg = RemoteControlDialog(
        "u", "LSA", [Sink(id="hv", name="HV", kind=SinkKind.TOGGLE, value=False)],
        [], send_command=lambda *a: sent.append(a), send_config=lambda *a, **k: None,
        dashboard=dash)
    chk = dlg._sink_widgets["hv"]
    assert isinstance(chk, QCheckBox) and not chk.isChecked()

    dash._sinks = [Sink(id="hv", name="HV", kind=SinkKind.TOGGLE, value=True)]
    dash.ports_changed.emit()                        # the device re-announced HV=on
    assert chk.isChecked()                           # reflected live…
    assert sent == []                                # …WITHOUT re-sending a command
    dlg.close()



@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "1e999", "abc", ""])
def test_remote_dialog_rejects_non_finite_setpoint(qapp, text):
    """A remote SETPOINT edit only sends a finite number. 'nan'/'inf'/'1e999' parse as
    floats and used to go out over the wire; garbage was dropped silently. Both now
    send nothing and flag the edit (CG-3); a valid entry sends and clears the flag."""
    from ferrodac.core.device import Param, Sink
    from ferrodac.ui.docks import RemoteControlDialog

    sent = []
    dlg = RemoteControlDialog(
        "u", "PSU", [Sink(id="v", name="V", kind=SinkKind.SETPOINT,
                          params=(Param("v", unit="V"),), value=1.0)],
        [], send_command=lambda *a: sent.append(a), send_config=lambda *a, **k: None)
    try:
        edit = dlg._setpoint_edits["v"]
        assert "v" not in dlg._sink_widgets          # _apply_state stays toggle/combo-only
        edit.setText(text)
        edit.returnPressed.emit()
        assert sent == []
        assert edit.property("invalid") is True
        assert edit.toolTip()

        edit.setText("12.5")
        edit.returnPressed.emit()
        assert sent == [("u", "v", 12.5)]
        assert edit.property("invalid") is False
        assert edit.toolTip() == ""
    finally:
        dlg.close()

def test_devices_panel_lists_remote_available_and_add_routes(qapp):
    """The Devices window shows other clients' available devices grouped by client,
    and Add routes to that client (request_add_remote); the share toggle reflects/sets."""
    from qtpy.QtCore import QObject, Signal
    from qtpy.QtWidgets import QPushButton
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.device import DeviceDescriptor, Interface, Status
    from ferrodac.ui.docks import DevicesPanel

    class _FakeHub(QObject):
        remote_available_changed = Signal()

        def __init__(self):
            super().__init__()
            self.share_devices = True
            self.added = []
            self.removed = []
            self._ra = {}

        def remote_available(self):
            return dict(self._ra)

        def active_remote(self):
            return {}

        def set_share_devices(self, on):
            self.share_devices = bool(on)

        def request_add_remote(self, aid, iid):
            self.added.append((aid, iid))

        def request_remove_remote(self, uuid):
            self.removed.append(uuid)

    hub = _FakeHub()
    # a real instrument: an available simulated one is hidden by default
    hub._ra = {"ferrodac@rig-1": [DeviceDescriptor(
        instance_id="tpg:COM3", driver="tpg256a", name="Gauge",
        interface=Interface(kind="hub"), status=Status.DISCOVERED)]}
    mgr = DeviceManager([], engine=Engine(), registry=None)   # no local devices
    panel = DevicesPanel(mgr, on_configure=lambda iid: None, hub=hub)

    assert not panel._remote_pane.isHidden()                  # section shown
    assert "(1)" in panel._remote_label.text()
    adds = [b for b in panel.findChildren(QPushButton) if b.text() == "Add"]
    assert adds, "no Add button for the remote device"
    adds[0].click()
    assert hub.added == [("ferrodac@rig-1", "tpg:COM3")]      # routed by agent_id

    assert panel._share.isChecked()                           # opt-out default on
    panel._share.setChecked(False)
    assert hub.share_devices is False

    hub._ra = {}                                              # client left → section hides
    panel._rebuild_remote()
    assert panel._remote_pane.isHidden()


def test_devices_panel_active_remote_shows_remove_and_routes(qapp):
    """A device we onboarded from another client appears in the Devices window with a
    Remove button that asks the owning client to retire it — routed by uuid via
    request_remove_remote (the reverse of the Add)."""
    from qtpy.QtCore import QObject, Signal
    from qtpy.QtWidgets import QPushButton
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.device import DeviceDescriptor, Interface, Status
    from ferrodac.ui.docks import DevicesPanel

    class _FakeHub(QObject):
        remote_available_changed = Signal()

        def __init__(self):
            super().__init__()
            self.share_devices = True
            self.removed = []
            self._active = {}

        def remote_available(self):
            return {}

        def active_remote(self):
            return dict(self._active)

        def set_share_devices(self, on):
            self.share_devices = bool(on)

        def request_add_remote(self, aid, iid):
            pass

        def request_remove_remote(self, uuid):
            self.removed.append(uuid)

    hub = _FakeHub()
    desc = DeviceDescriptor(instance_id="sim:psu:1", driver="fake_psu", name="Rig PSU",
                            interface=Interface(kind="hub"), status=Status.DISCOVERED)
    hub._active = {"ferrodac@rig-1": [("psu-uuid-1", desc)]}
    mgr = DeviceManager([], engine=Engine(), registry=None)     # no local devices
    panel = DevicesPanel(mgr, on_configure=lambda iid: None, hub=hub)

    assert not panel._remote_pane.isHidden() and "(1)" in panel._remote_label.text()
    removes = [b for b in panel.findChildren(QPushButton) if b.text() == "Remove"]
    assert removes, "no Remove button for the active remote device"
    removes[0].click()
    assert hub.removed == ["psu-uuid-1"]                        # routed by uuid, not instance_id


def test_remote_options_surface_for_the_config_dialog(qapp):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.device import Option
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea

    dash = Dashboard(WorkspaceArea(), Engine(),
                     DeviceManager([], engine=Engine(), registry=None))
    opts = [Option(key="mode", name="Mode", kind="choice", value="fast",
                   choices=(("fast", "Fast"),))]
    dash.add_remote_device("dev-uuid", "Dev", [("x", "X", "float", "")],
                           sinks=(), options=opts)
    assert [o.key for o in dash.remote_options("dev-uuid")] == ["mode"]
    dash.remove_remote_device("dev-uuid")
    assert dash.remote_options("dev-uuid") == []


def test_curate_dialog_includes_video_sources(qapp):
    """Camera/video sources (dtype 'image'/'video') are tickable in the Curate dialog —
    the dtype allowlist previously dropped them, so a remote camera couldn't be curated
    (the remote-video-not-selectable bug)."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    from ferrodac.ui.docks import _SourceCurateDialog

    dash = Dashboard(WorkspaceArea(), Engine(),
                     DeviceManager([], engine=Engine(), registry=None))
    dash.add_remote_device("cam-uuid", "Rig Cam",
                           [("frame", "Video", "image", ""),
                            ("temp", "Temp", "float", "C")])
    dlg = _SourceCurateDialog(dash.source_ports(), [], None)
    assert "cam-uuid/frame" in dlg._checks           # the video source got a checkbox…
    assert "cam-uuid/temp" in dlg._checks            # …and the scalar still does
    dlg.deleteLater()


def test_only_a_hub_device_this_client_asked_for_is_announced_for_curation(qapp):
    """HubController.remote_device_added (the app's remote auto-curate) fires for a hub
    device THIS client asked to onboard (request_add_remote), once it is active, and
    never for the catalog's other devices: the snapshot on connect lists every bench's
    devices, and curating them all would undo the project's curation. A refused
    request is forgotten, so the device turning up later (its bench adds it) is not
    announced either."""
    import time
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.hubclient import HubController
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea

    engine = Engine()
    mgr = DeviceManager([], engine=engine, registry=None)
    dash = Dashboard(WorkspaceArea(), engine, mgr)
    hub = HubController(dash, engine, mgr)
    sent = []

    class _Viewer:
        def add_remote_device(self, agent_id, instance_id, on_result=None):
            sent.append((agent_id, instance_id, on_result))

    hub._viewer = _Viewer()
    seen = []
    hub.remote_device_added.connect(seen.append)

    def catalog(etype, uuid, iid, agent="ferrodac@bench-b"):
        hub._on_catalog_gui(etype, pb.DeviceDescriptor(
            uuid=uuid, instance_id=iid, name="LSC", agent_id=agent, online=True,
            sources=[pb.SourcePort(id="p1", name="P1", dtype=pb.SCALAR)]))

    catalog("ADDED", "u-other", "lsc:COM3")              # the connect snapshot
    assert "u-other/p1" in {sp.key for sp in dash.source_ports()}   # shown, but…
    assert seen == []                                    # …not ours to curate
    hub.request_add_remote("ferrodac@bench-b", "lsc:COM6")
    assert [s[:2] for s in sent] == [("ferrodac@bench-b", "lsc:COM6")]
    catalog("ADDED", "u-c6", "lsc:COM6", agent="ferrodac@bench-c")   # same iid, other bench
    assert seen == []
    catalog("ADDED", "u-ours", "lsc:COM6")               # the one we asked for, active
    assert seen == ["u-ours"]
    catalog("UPDATED", "u-ours", "lsc:COM6")             # a re-announce: once only
    assert seen == ["u-ours"]
    hub.request_add_remote("ferrodac@bench-b", "lsc:COM7")
    sent[-1][2](False, "no such available device")       # refused (the viewer's loop)
    deadline = time.time() + 2.0
    while ("ferrodac@bench-b", "lsc:COM7") in hub._requested_adds \
            and time.time() < deadline:
        qapp.processEvents()
    catalog("ADDED", "u-later", "lsc:COM7")              # its bench adds it later
    assert seen == ["u-ours"]
    hub._viewer = None
    dash.deleteLater()
    hub.deleteLater()


def test_remote_sink_becomes_a_writable_port_routed_over_the_hub(qapp):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.device import Sink, Param
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea

    dash = Dashboard(WorkspaceArea(), Engine(),
                     DeviceManager([], engine=Engine(), registry=None))
    sinks = [Sink(id="voltage", name="Set Voltage", kind=SinkKind.SETPOINT,
                  params=(Param("v", "float", "V", minimum=0.0, maximum=30.0),)),
             Sink(id="enable", name="Enable", kind=SinkKind.TOGGLE)]
    dash.add_remote_device("psu-uuid", "Sim PSU",
                           [("voltage", "Voltage", "float", "V")], sinks)

    sp = dash._sinks.get("psu-uuid#voltage")
    assert sp is not None and sp.remote                      # a writable REMOTE port
    assert sp.device_id == "psu-uuid" and sp.sink_id == "voltage"
    assert sp.smin == 0.0 and sp.smax == 30.0                # range carried for a slider

    # a write routes to send_command (the wire), NOT the local manager, keyed by uuid
    calls = []
    dash.send_command = lambda uuid, sid, val: calls.append((uuid, sid, val))
    dash._write_to_device(sp, 12.0)
    assert calls == [("psu-uuid", "voltage", 12.0)]

    # the config dialog's inputs: sinks + name + origin
    assert [s.id for s in dash.remote_sinks("psu-uuid")] == ["voltage", "enable"]
    assert dash.remote_name("psu-uuid") == "Sim PSU"
    assert dash.source_origin("psu-uuid/voltage") == "remote"

    # leaving the catalog drops the control ports and unbinds them
    dash.remove_remote_device("psu-uuid")
    assert "psu-uuid#voltage" not in dash._sinks
    assert dash.remote_sinks("psu-uuid") == []


def test_hub_agent_command_passes_through_the_sink_contract(qapp):
    """An agent applying a hub command (viewer -> hub -> this client) writes through the
    same sink-value contract as a local write: the string 'false' is a real False (an
    older viewer put strings on the wire), and a NaN setpoint is refused in the Ack."""
    from types import SimpleNamespace

    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.devices.fake import FakePowerSupply
    from ferrodac.ui.hubclient import HubController

    mgr = DeviceManager([], engine=Engine(), registry=None)
    dev = FakePowerSupply.discover()[0]
    dev.set_uuid("u-psu")
    mgr._active[dev.instance_id] = dev
    host = SimpleNamespace(manager=mgr)

    dev._sink_values["enable"] = True
    assert HubController._on_agent_command(host, "u-psu", "enable", "false") == (True, "")
    assert dev._sink_values["enable"] is False

    ok, detail = HubController._on_agent_command(host, "u-psu", "voltage", float("nan"))
    assert ok is False and "finite" in detail
    assert dev._sink_values["voltage"] == 5.0
