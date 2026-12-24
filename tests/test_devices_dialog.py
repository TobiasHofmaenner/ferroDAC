"""The Devices window: a "Show simulated devices" toggle and resizable sections
(user request 2026-12-15: "can we have a toggle for 'sim devices' in the device
dialog? it really clutters everything, they should be hidden by default" and "the
view is split into 3 parts, own, active and external; the UI should allow moving
the boundary to show more or less of one category").

Every bench ships the fake_* devices and every client advertised its own over the
hub, so "Available" and "Available on other clients" filled up with Sim Gauge Ctrl
copies. They are hidden unless the toggle (off by default, remembered per machine)
is on; an ACTIVE simulated device always shows, badged SIM. A bench no longer
offers its available sims to other clients at all (one it added is active and is
still shared); 1.4 benches still do, which the toggle covers. The three sections sit
in a vertical splitter whose proportions are remembered per machine and restored
at any window height."""

import json

import pytest

from ferrodac.core.device import DeviceDescriptor, Interface, Status, is_simulated

AGENT = "ferrodac@BERLIX"


def _desc(iid, driver, name, kind, status=Status.DISCOVERED):
    return DeviceDescriptor(instance_id=iid, driver=driver, name=name,
                            interface=Interface(kind=kind), status=status)


def _local_available():
    return [_desc("sim:gauge:A", "fake_gauge", "Sim Gauge Ctrl A (kali)", "sim"),
            _desc("sim:temp:1", "fake_temp", "Sim Thermometer 1 (kali)", "sim"),
            _desc("tpg:/dev/ttyUSB0", "tpg256a", "TPG 256 A", "rs232")]


def _local_active():
    return [_desc("sim:psu:1", "fake_psu", "Sim Power Supply (kali)", "sim",
                  Status.CONNECTED),
            _desc("lsc:/dev/ttyACM0", "lsc", "LSC", "usb-serial", Status.CONNECTED)]


def _remote_available():
    # what HubController._display_descriptor builds: interface kind "hub", so only the
    # driver and the instance id say "simulated"
    return {AGENT: [_desc("sim:gauge:A", "fake_gauge", "Sim Gauge Ctrl A (BERLIX)", "hub"),
                    _desc("sim:rga:1", "fake_rga", "Sim RGA (BERLIX)", "hub"),
                    _desc("next:COM3", "edwards_next", "nEXT 85", "hub")]}


# -- the helper (Qt-free) ----------------------------------------------------------
def test_is_simulated_for_local_and_hub_descriptors_and_no_real_driver():
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.devices import fake

    fakes = [fake.FakeGaugeController, fake.FakeThermometer, fake.FakePowerSupply,
             fake.FakeRGA]
    for cls in fakes:
        for dev in cls.discover():
            local = dev.describe()
            assert is_simulated(local), local.instance_id
            # the same device as another client sees it over the hub
            remote = _desc(local.instance_id, local.driver, local.name, "hub")
            assert is_simulated(remote), local.instance_id
    fake_drivers = {cls.driver for cls in fakes}
    # the shipped drivers (the registry also holds the ones other tests register)
    real = [cls for cls in load_builtin_drivers()
            if cls.__module__.startswith("ferrodac.devices.")
            and cls.driver not in fake_drivers]
    assert {"tpg256a", "lsc", "edwards_next", "camera"} <= {cls.driver for cls in real}
    for cls in real:
        for kind in ("hub", "rs232"):
            assert not is_simulated(_desc(f"{cls.driver}:COM3", cls.driver, "X", kind)), \
                cls.driver
    assert is_simulated(_desc("x", "anything", "X", "sim"))     # the interface alone


# -- the panel ---------------------------------------------------------------------
@pytest.fixture
def devices_settings(qapp):
    """The Devices-window keys start unset (fresh machine) and are dropped again:
    the session shares one settings file."""
    from ferrodac.ui._common import app_settings
    app_settings().remove("devices")
    yield app_settings
    app_settings().remove("devices")


def _stub_manager(available=(), active=()):
    from qtpy.QtCore import QObject, Signal

    class _Manager(QObject):
        available_changed = Signal()
        active_changed = Signal()

        def __init__(self):
            super().__init__()
            self.available = list(available)
            self.active = list(active)
            self.added = []

        def available_descriptors(self):
            return list(self.available)

        def active_descriptors(self):
            return list(self.active)

        def add(self, iid, user=False):
            self.added.append(iid)

        def remove(self, iid):
            pass

    return _Manager()


def _stub_hub(available=None, active=None):
    from qtpy.QtCore import QObject, Signal

    class _Hub(QObject):
        remote_available_changed = Signal()

        def __init__(self):
            super().__init__()
            self.share_devices = True
            self.ra = dict(available or {})
            self.act = dict(active or {})

        def remote_available(self):
            return dict(self.ra)

        def active_remote(self):
            return dict(self.act)

        def set_share_devices(self, on):
            self.share_devices = bool(on)

        def request_add_remote(self, aid, iid):
            pass

        def request_remove_remote(self, uuid):
            pass

    return _Hub()


def _cards(layout):
    from ferrodac.ui.docks import DeviceCard
    out = []
    for i in range(layout.count()):
        w = layout.itemAt(i).widget()
        if isinstance(w, DeviceCard):
            out.append(w)
    return out


def _names(layout):
    return [c.desc.name for c in _cards(layout)]


def _has_badge(card):
    from qtpy.QtWidgets import QLabel
    return card.findChild(QLabel, "SimBadge") is not None


def test_simulated_devices_hidden_by_default_and_shown_when_toggled(devices_settings):
    from ferrodac.ui.docks import DevicesPanel
    mgr = _stub_manager(available=_local_available())
    hub = _stub_hub(available=_remote_available())
    panel = DevicesPanel(mgr, on_configure=lambda iid: None, hub=hub)

    assert not panel._show_sim.isChecked()                       # off on a fresh machine
    assert _names(panel._avail_layout) == ["TPG 256 A"]
    assert _names(panel._remote_layout) == ["nEXT 85"]
    assert panel._avail_label.text() == "Available  (1)  ·  2 simulated hidden"
    assert panel._remote_label.text() == "On other clients  (1)  ·  2 simulated hidden"

    panel._show_sim.setChecked(True)
    assert _names(panel._avail_layout) == ["Sim Gauge Ctrl A (kali)",
                                           "Sim Thermometer 1 (kali)", "TPG 256 A"]
    assert _names(panel._remote_layout) == ["Sim Gauge Ctrl A (BERLIX)", "Sim RGA (BERLIX)",
                                            "nEXT 85"]
    assert panel._avail_label.text() == "Available  (3)"
    assert panel._remote_label.text() == "On other clients  (3)"
    sims = [c for c in _cards(panel._avail_layout) + _cards(panel._remote_layout)
            if is_simulated(c.desc)]
    assert sims and all(_has_badge(c) for c in sims)              # shown → badged SIM

    panel._show_sim.setChecked(False)
    assert _names(panel._avail_layout) == ["TPG 256 A"]

    # a newly discovered simulated device follows the toggle too
    mgr.available.append(_desc("sim:rga:1", "fake_rga", "Sim RGA (kali)", "sim"))
    mgr.available_changed.emit()
    assert _names(panel._avail_layout) == ["TPG 256 A"]
    assert "3 simulated hidden" in panel._avail_label.text()


def test_other_clients_section_hidden_while_only_hidden_sims_remain(devices_settings):
    """A 1.4 bench still advertises its sims, so with the toggle off a client that
    offers only those would leave an empty section: it goes away (as with no other
    client at all) and comes back when the toggle lists them."""
    from ferrodac.ui.docks import DevicesPanel
    sims_only = {AGENT: _remote_available()[AGENT][:2]}
    hub = _stub_hub(available=sims_only)
    panel = DevicesPanel(_stub_manager(), on_configure=lambda iid: None, hub=hub)
    assert _names(panel._remote_layout) == []
    assert panel._remote_pane.isHidden()

    panel._show_sim.setChecked(True)
    assert not panel._remote_pane.isHidden()
    assert panel._remote_label.text() == "On other clients  (2)"
    panel._show_sim.setChecked(False)
    assert panel._remote_pane.isHidden()

    hub.ra = _remote_available()                  # a real instrument next to the sims
    hub.remote_available_changed.emit()
    assert not panel._remote_pane.isHidden()
    assert panel._remote_label.text() == "On other clients  (1)  ·  2 simulated hidden"


def test_active_simulated_device_stays_visible_with_sim_badge(devices_settings):
    from ferrodac.ui.docks import DevicesPanel
    from ferrodac.ui.hubclient import HubController
    import types

    # an active remote sim, as the hub catalog delivers it
    dev = types.SimpleNamespace(instance_id="sim:psu:1", driver="fake_psu",
                                name="Sim Power Supply (BERLIX)", hardware_id="",
                                firmware="", sources=[])
    remote = HubController._display_descriptor(dev)
    assert remote.interface.kind == "hub" and is_simulated(remote)
    hub = _stub_hub(active={AGENT: [("psu-uuid", remote)]})
    panel = DevicesPanel(_stub_manager(active=_local_active()),
                         on_configure=lambda iid: None, hub=hub)

    assert not panel._show_sim.isChecked()
    cards = {c.desc.name: c for c in _cards(panel._active_layout)}
    assert set(cards) == {"Sim Power Supply (kali)", "LSC"}       # nothing vanished
    assert _has_badge(cards["Sim Power Supply (kali)"])
    assert not _has_badge(cards["LSC"])
    assert panel._active_label.text() == "Active  (2)"
    # the sim WE onboarded from another client keeps its Remove card, badged
    [onboarded] = _cards(panel._remote_layout)
    assert onboarded.desc.name == "Sim Power Supply (BERLIX)" and _has_badge(onboarded)
    assert panel._remote_label.text() == "On other clients  (1)"


def test_show_simulated_persists_across_a_new_window(qapp, devices_settings):
    from ferrodac.ui.docks import SHOW_SIM_KEY, DevicesWindow
    mgr = _stub_manager(available=_local_available())

    win = DevicesWindow(mgr, on_configure=lambda iid: None)
    assert not win.panel._show_sim.isChecked()
    win.panel._show_sim.setChecked(True)
    win.close()
    qapp.processEvents()
    assert devices_settings().value(SHOW_SIM_KEY, False, type=bool) is True

    win = DevicesWindow(mgr, on_configure=lambda iid: None)
    assert win.panel._show_sim.isChecked()
    assert len(_names(win.panel._avail_layout)) == 3              # the sims are listed
    win.panel._show_sim.setChecked(False)
    win.close()
    qapp.processEvents()

    win = DevicesWindow(mgr, on_configure=lambda iid: None)
    assert not win.panel._show_sim.isChecked()
    assert _names(win.panel._avail_layout) == ["TPG 256 A"]
    win.close()


# -- the resizable sections ----------------------------------------------------------
def _ratios(splitter):
    sizes = splitter.sizes()
    return [s / sum(sizes) for s in sizes]


def _drag(qapp, splitter, index, dy):
    """A real mouse drag of handle `index` by `dy` pixels."""
    from qtpy.QtCore import QPoint, Qt
    from qtpy.QtTest import QTest
    handle = splitter.handle(index)
    at = handle.rect().center()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    QTest.mouseMove(handle, at + QPoint(0, dy))
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       at + QPoint(0, dy))
    qapp.processEvents()


def _window(height, hub=None):
    from ferrodac.ui.docks import DevicesWindow
    hub = hub if hub is not None else _stub_hub(available=_remote_available())
    win = DevicesWindow(_stub_manager(available=_local_available(),
                                      active=_local_active()),
                        on_configure=lambda iid: None, hub=hub)
    win.resize(460, height)
    win.show()
    return win


def test_sections_sit_in_a_vertical_splitter_that_never_collapses_one(qapp,
                                                                        devices_settings):
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QSplitter
    win = _window(680)
    try:
        qapp.processEvents()
        panel = win.panel
        sp = panel.splitter
        assert isinstance(sp, QSplitter) and sp.orientation() == Qt.Orientation.Vertical
        assert sp.count() == 3 and not sp.childrenCollapsible()
        assert not any(sp.isCollapsible(i) for i in range(3))
        labels = [panel._avail_label, panel._active_label, panel._remote_label]
        assert [sp.widget(i).isAncestorOf(labels[i]) for i in range(3)] == [True] * 3
        assert _ratios(sp) == pytest.approx([0.25, 0.5, 0.25], abs=0.02)   # 1/2/1

        # drag both boundaries as far as they go, both ways: every header stays in view
        for index, dy in ((1, -2000), (2, -2000), (2, 2000), (1, 2000)):
            _drag(qapp, sp, index, dy)
            for i, label in enumerate(labels):
                pane = sp.widget(i)
                assert pane.height() >= label.height() > 0, (index, dy, i)
                assert label.geometry().bottom() < pane.height(), (index, dy, i)
    finally:
        win.close()


def test_splitter_proportions_persist_and_restore_at_another_height(qapp,
                                                                    devices_settings):
    from ferrodac.ui.docks import SPLIT_KEY
    win = _window(680)
    qapp.processEvents()
    sp = win.panel.splitter
    _drag(qapp, sp, 1, 150)                      # more room for Available
    _drag(qapp, sp, 2, 60)                       # less for the other clients
    dragged = _ratios(sp)
    assert dragged[0] > 0.4 and dragged[2] < 0.2
    win.close()                                  # right away: the pending save lands
    qapp.processEvents()
    saved = json.loads(devices_settings().value(SPLIT_KEY, "", type=str))
    assert saved == pytest.approx(dragged, abs=0.01)

    for height in (1000, 520):                   # taller and shorter than before
        win = _window(height)
        try:
            qapp.processEvents()
            assert _ratios(win.panel.splitter) == pytest.approx(dragged, abs=0.02), height
        finally:
            win.close()
            qapp.processEvents()


def test_split_save_keeps_the_share_of_a_hidden_section(qapp, devices_settings):
    """No other clients → that section is hidden; dragging the Available/Active
    boundary leaves its saved share for when it comes back."""
    from ferrodac.ui.docks import SPLIT_KEY
    devices_settings().setValue(SPLIT_KEY, json.dumps([0.2, 0.4, 0.4]))
    hub = _stub_hub()                            # nothing on other clients
    win = _window(680, hub=hub)
    try:
        qapp.processEvents()
        panel = win.panel
        assert panel._remote_pane.isHidden()
        _drag(qapp, panel.splitter, 1, 100)
        panel.save_split()
        saved = json.loads(devices_settings().value(SPLIT_KEY, "", type=str))
        assert saved[2] == pytest.approx(0.4, abs=0.001)
        assert saved[0] > 0.3 and sum(saved) == pytest.approx(1.0, abs=0.001)

        hub.ra = _remote_available()             # a client appears: its share is back
        hub.remote_available_changed.emit()
        qapp.processEvents()
        assert not panel._remote_pane.isHidden()
        assert _ratios(panel.splitter)[2] == pytest.approx(0.4, abs=0.03)
    finally:
        win.close()


def test_unreadable_saved_proportions_fall_back_to_the_default(qapp, devices_settings):
    from ferrodac.ui.docks import SPLIT_KEY, load_split_ratios
    for bad in ("not json", "[1, 2]", "[1, -1, 1]", '{"a": 1}', "[1, NaN, 1]", "7"):
        devices_settings().setValue(SPLIT_KEY, bad)
        assert load_split_ratios() == [0.25, 0.5, 0.25], bad
    devices_settings().setValue(SPLIT_KEY, "[2, 1, 1]")
    assert load_split_ratios() == pytest.approx([0.5, 0.25, 0.25])


def test_a_bench_does_not_offer_its_simulated_devices_to_other_clients():
    """Every bench ships the same sims: offering them to other clients only
    cluttered everyone's Devices window. Available sims stay off the hub; a sim
    this bench ADDED is active and is still published, and a remote add of an
    unoffered sim is refused like any device not on offer."""
    from ferrodac.core.device import DeviceDescriptor, Interface, Status
    from ferrodac.ui.hubclient import HubController

    sim = DeviceDescriptor(instance_id="sim:gauge:1", driver="fake_gauge",
                           name="Sim Gauge", interface=Interface(kind="sim"),
                           status=Status.DISCOVERED)
    real = DeviceDescriptor(instance_id="serial:COM6", driver="lsc", name="LSC",
                            interface=Interface(kind="serial"),
                            status=Status.DISCOVERED)
    running_sim = DeviceDescriptor(instance_id="sim:psu:1", driver="fake_psu",
                                   name="Sim PSU", interface=Interface(kind="sim"),
                                   status=Status.CONNECTED)

    class _Mgr:
        def available_descriptors(self):
            return [sim, real]

        def active_descriptors(self):
            return [running_sim]

        def is_active(self, iid):
            return iid == running_sim.instance_id

    class _Agent:
        def __init__(self):
            self.calls = []

        def set_devices(self, active, available=()):
            self.calls.append((list(active), list(available)))

    hc = HubController(None, None, None)
    hc.manager = _Mgr()
    hc._agent = _Agent()
    hc._advertise_now()
    active, available = hc._agent.calls[-1]
    assert [d.instance_id for d in available] == ["serial:COM6"]
    assert [d.instance_id for d in active] == ["sim:psu:1"]       # added: still shared
    ok, detail = hc._on_agent_add_device("sim:gauge:1")
    assert not ok and detail == "no such available device"
    hc.set_share_devices(False)
    hc._advertise_now()
    assert hc._agent.calls[-1][1] == []


# -- an added device in a project with a curated channel list --------------------------
@pytest.mark.ui
def test_an_added_device_joins_the_curated_list(qapp, make_window):
    """Until 1.4.6 its channels were looked up in the dashboard before the dashboard had
    them, so none was added and the project hid the device just added."""
    from qtpy.QtCore import QEventLoop, Qt, QTimer

    from ferrodac.devices.fake import FakeThermometer

    def run(ms=50):                                   # a real event loop: its order counts
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()
    w = make_window()
    proj = w._project_mgr.active
    proj.set_sources([{"key": "other/ch1"}])
    w._apply_source_lens()
    dev = FakeThermometer.discover()[0]
    ids = {s.id for s in dev.describe().sources}
    for user in (False, True):                        # a restore adds nothing; the user does
        w.manager._available[dev.instance_id] = dev
        w.manager.add(dev.instance_id, user=user)
        run()
        assert proj.source_keys() == {"other/ch1"} | (
            {f"{dev.uuid}/{i}" for i in ids} if user else set())
        if not user:
            w.manager.remove(dev.instance_id)
            run()
    assert w.dashboard.source_lens == proj.source_keys()
    rows = w.navigator._tree.findItems(next(iter(ids)), Qt.MatchExactly | Qt.MatchRecursive)
    assert not rows                                   # listed by name, not by a bare id
