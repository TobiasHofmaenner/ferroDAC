"""Devices of one name are told apart (user request #22, DESIGN §6.2): grouped by
device, not by name, and, only while names clash, named with the first thing that
separates them: asset tag, bench, the instrument's own serial, port, else a number."""

import time

import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import (DeviceDescriptor, Interface, Param, RateControl, RateMode,
                                  Sink, SinkKind, Source)
from ferrodac.core.devicenames import (DeviceFacts, bench_of, device_title, distinguish,
                                       identity_text, local_facts, recorded_facts,
                                       remote_facts)
from ferrodac.core.sourceid import compose_label

TPG = "TPG 256 A"


# -- what tells them apart (Qt-free) --------------------------------------------------
def _d(ident, name=TPG, **kw):
    return DeviceFacts(ident, name, **{"bench": "durga", **kw})


@pytest.mark.parametrize("devices, expected", [
    # a name of its own: nothing to tell
    ([_d("a", port="COM6"), _d("b", "Load lock", port="COM7")], {}),
    # the order: asset tag, bench, serial, port, number — the first that separates
    ([_d("a", asset_tag="LAB-1", port="COM6"), _d("b", asset_tag="LAB-2", port="COM7")],
     {"a": "LAB-1", "b": "LAB-2"}),
    ([_d("a", port="COM6"), _d("b", bench="labor1", port="COM7")],
     {"a": "durga", "b": "labor1"}),
    ([_d("a", port="COM6", serial="24-281"), _d("b", port="COM7", serial="24-280")],
     {"a": "24-281", "b": "24-280"}),
    # … a serial only one of them reported says nothing about the other: the port
    ([_d("a", port="COM6", serial="24-281"), _d("b", port="COM7")],
     {"a": "COM6", "b": "COM7"}),
    ([_d("a", port="COM6", serial="24-281"), _d("b", port="COM7", serial="24-280"),
      _d("c", bench="labor1", serial="24-282")],
     {"a": "durga, 24-281", "b": "durga, 24-280", "c": "labor1"}),
    ([_d("a", serial="24-281"), _d("b", serial="24-280")], {"a": "24-281", "b": "24-280"}),
    ([_d("a"), _d("b")], {"a": "#1", "b": "#2"}),
    # a field only one of them has does not separate them …
    ([_d("a", asset_tag="LAB-1", port="COM6"), _d("b", port="COM7")],
     {"a": "COM6", "b": "COM7"}),
    ([_d("a", port="COM6"), _d("b")], {"a": "#1", "b": "#2"}),
    # … nor one that is the same on both
    ([_d("a", asset_tag="RACK", port="COM6"), _d("b", asset_tag="RACK", port="COM7")],
     {"a": "COM6", "b": "COM7"}),
    # a field that separates only some: the rest by the next one that can
    ([_d("a", port="COM6"), _d("b", port="COM7"), _d("c", bench="labor1", port="COM6")],
     {"a": "durga, COM6", "b": "durga, COM7", "c": "labor1"}),
    # … the same way: asset tags first, though a colleague's device never shows one here
    ([_d("a", asset_tag="LAB-1", port="COM6"), _d("b", asset_tag="LAB-2", port="COM7"),
      _d("c", bench="labor1", port="COM6")],
     {"a": "durga, LAB-1", "b": "durga, LAB-2", "c": "labor1"}),
    ([_d("a", port="COM6"), _d("b", port="COM6"), _d("c", bench="labor1")],
     {"a": "durga, #1", "b": "durga, #2", "c": "labor1"}),
    # one of which nothing is known does not take the others' ports away
    ([_d("a", port="COM6"), _d("b", port="COM7"), _d("c")],
     {"a": "COM6", "b": "COM7", "c": "#3"}),
    # no name at all: only numbered, and never mixed up with a named one
    ([_d("a", "", port="COM6"), _d("b", "", port="COM7"), _d("c")], {"a": "#1", "b": "#2"}),
    ([_d("a", "")], {}),
])
def test_the_first_thing_that_separates_them(devices, expected):
    assert distinguish(devices) == expected
    assert distinguish(reversed(devices)) == expected       # not the order they came in


def test_an_asset_tag_two_devices_read_from_one_journal_entry_is_not_used():
    """The journal keys an entry by the raw hardware id. Two instruments behind one
    adapter share that id, so a tag typed for one shows on both: it says nothing,
    neither between them nor against a third."""
    a = _d("a", asset_tag="LAB-1", journal_key="TPG256A:X", port="COM6")
    b = _d("b", asset_tag="LAB-1", journal_key="TPG256A:X", port="COM7")
    c = _d("c", asset_tag="LAB-3", journal_key="TPG256A:Y", port="COM8")
    assert distinguish([a, b, c]) == {"a": "COM6", "b": "COM7", "c": "COM8"}
    other = _d("o", "Chiller", journal_key="TPG256A:Y")      # shared with another name
    assert distinguish([a, c, other]) == {"a": "COM6", "c": "COM8"}


def test_the_number_is_the_order_they_were_added_here_then_the_id():
    devices = [_d("a", order=7), _d("b", order=2), _d("y"), _d("x")]
    want = {"b": "#1", "a": "#2", "x": "#3", "y": "#4"}
    assert distinguish(devices) == want
    from ferrodac.core.identity import DeviceRegistry, Fingerprint
    reg = DeviceRegistry()
    ids = [reg.register(Fingerprint("d", str(i))) for i in range(3)]
    assert [reg.onboarding_order()[u] for u in ids] == [0, 1, 2]


def test_only_drivers_that_read_a_serial_offer_one():
    """The hardware id of most drivers is the USB adapter's serial, printed nowhere a
    user looks. The flag is per driver, and a port is never taken for a serial."""
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.devices import edwards_next, keithley6221, lsa31, lsc, tpg256a
    flagged = {c.driver for c in load_builtin_drivers()
               if getattr(c, "instrument_serial", "")
               and c.__module__.startswith("ferrodac.devices")}
    assert flagged == {"lsa31", "lsc", "keithley6221", "edwards_next"}

    def facts(dev):
        return local_facts(dev.describe(), bench="durga")
    pump = edwards_next.PumpInfo(edwards_next.Candidate("usb", "3-3"), 1,
                                 edwards_next.PumpIdentity("nEXT-P1", serial="E1234"))
    cases = [
        (tpg256a.TPG256ADevice(tpg256a.ProbeResult(
            port="COM6", baud=9600, gauges=[], serial="FT4ABC12")), "COM6", ""),
        (lsa31.LSA31Device(lsa31.ProbeResult("COM5", "24-281")), "COM5", "24-281"),
        (lsa31.LSA31Device(lsa31.ProbeResult("COM5", "")), "COM5", ""),
        (lsc.LSCDevice(lsc.ProbeResult("COM4", "25-1")), "COM4", "25-1"),
        (keithley6221.Keithley6221Device(
            keithley6221.ProbeResult("COM3", serial="4012345")), "COM3", "4012345"),
        (keithley6221.Keithley6221Device(               # no serial: the adapter's is not one
            keithley6221.ProbeResult("COM3", usb_serial="FT9")), "COM3", ""),
        (edwards_next.EdwardsNextDevice(pump), "usb:3-3", "E1234"),
    ]
    for dev, port, serial in cases:
        f = facts(dev)
        assert (f.port, f.serial) == (port, serial), dev.driver
        d = dev.describe()
        # over the hub and in the store: the same serial, and the port if an id has it
        remote = remote_facts("u", d.name, driver=d.driver, instance_id=d.instance_id,
                              hardware_id=d.hardware_id or "", agent_id="ferrodac@labor1")
        rec = recorded_facts("u", {"name": d.name, "driver": d.driver, "serial": "typed in",
                                   "instance_id": d.instance_id}, bench="durga",
                             hardware_id=f"{d.hardware_id}#{d.instance_id}")
        assert remote.serial == rec.serial == serial, dev.driver
        assert remote.port == rec.port and remote.port in ("", port)
        assert (remote.bench, rec.bench, rec.hardware_id) == (
            "labor1", "durga", d.hardware_id)


def test_every_bench_says_the_same():
    """A's two gauges and B's one, seen from both benches: the same text, so a legend,
    a report and a phone call mean the same instrument."""
    def seen_from(here):
        out = []
        for uid, bench, port in (("a1", "durga", "COM6"), ("a2", "durga", "COM7"),
                                 ("b1", "labor1", "COM6")):
            out.append(_d(uid, bench=bench, port=port, order=0) if bench == here else
                       remote_facts(uid, TPG, driver="tpg256a", instance_id=f"tpg:{port}",
                                    hardware_id="TPG256A:FT1", agent_id=f"ferrodac@{bench}"))
        return distinguish(out)
    assert seen_from("durga") == seen_from("labor1") == {
        "a1": "durga, COM6", "a2": "durga, COM7", "b1": "labor1"}
    assert [bench_of(a) for a in ("ferrodac@labor1", "rig-3", "?", "")] == [
        "labor1", "rig-3", "", ""]


def test_a_pair_with_serials_is_called_the_same_on_its_bench_and_in_the_hub():
    """An LSA3.1's announcement carries its serial and never its port. The bench itself
    knows both, and by the port it called the pair something no colleague saw."""
    from ferrodac.devices import lsa31
    devs = [lsa31.LSA31Device(lsa31.ProbeResult(port, serial)).describe()
            for port, serial in (("COM5", "24-280"), ("COM6", "24-281"))]
    here = [local_facts(d, bench="durga") for d in devs]
    there = [remote_facts(d.instance_id, d.name, driver=d.driver, instance_id=d.instance_id,
                          hardware_id=d.hardware_id or "", agent_id="ferrodac@durga")
             for d in devs]
    assert [f.port for f in here + there] == ["COM5", "COM6", "", ""]
    assert (list(distinguish(here).values()) == list(distinguish(there).values())
            == ["24-280", "24-281"])


@pytest.mark.ui
def test_the_devices_card_of_a_pair_with_serials_still_says_which_port(qapp):
    """Told apart by serial, a card showed the serial twice and the port nowhere, and
    the Devices window is where a user looks for the cable."""
    from qtpy.QtWidgets import QLabel

    from ferrodac.devices import lsa31
    from ferrodac.ui.docks import DeviceCard
    desc = lsa31.LSA31Device(lsa31.ProbeResult("COM5", "24-280")).describe()

    def shown(qual):
        card = DeviceCard(desc, True, lambda _iid: None, qual=qual)
        return [t for lab in card.findChildren(QLabel) for t in lab.text().split("   ·   ")]
    assert shown("24-280").count("COM5") == 1
    assert shown("durga, COM5").count("COM5") == 0            # already in what it says
    assert "COM5" not in shown("")                            # no clash: as before


def test_the_text():
    assert compose_label("Pirani", TPG, "COM6") == "Pirani · TPG 256 A (COM6)"
    assert compose_label("Pirani", TPG) == "Pirani · TPG 256 A"
    assert compose_label("PSU Voltage", "PSU", "COM6") == "PSU Voltage (COM6)"
    assert compose_label("Pressure", "", "#2") == "Pressure"      # unknown: headers only
    assert device_title(TPG, "COM6") == "TPG 256 A · COM6" and device_title(TPG) == TPG
    assert device_title("", "#2") == "Unknown device #2"
    tip = identity_text(_d("u-1", driver="tpg256a", port="COM6", hardware_id="TPG256A:X"))
    assert tip.splitlines() == [TPG, "Driver: tpg256a", "Bench: durga", "Port: COM6",
                                "Hardware id: TPG256A:X", "Device id: u-1"]


# -- the dashboard and its panels ------------------------------------------------------
class Gauge(BaseDevice):
    """Two channels and a setpoint on a named port; opens nothing."""
    driver = "test_same_name_gauge"

    @classmethod
    def discover(cls):
        return []

    def __init__(self, port, name=TPG, adapter=""):
        self.written = []
        super().__init__(
            instance_id=f"tpg:{port}", name=name,
            interface=Interface("rs232", {"port": port}),
            sources=[Source("ch1", "Pirani", "mbar"), Source("ch2", "Cathode", "mbar")],
            sinks=[Sink("sp", "Setpoint", SinkKind.SETPOINT,
                        (Param("v", "float", "mbar", minimum=0.0, maximum=10.0),), value=0.0)],
            rate=RateControl(RateMode.SETTABLE, 1.0, 1.0, 0.1, 4.0),
            hardware_id=f"TPG256A:{adapter or port}")

    def _connect(self):
        pass

    def _disconnect(self):
        pass

    def _read(self, source):
        return 1e-3, 0

    def _write(self, sink, value):
        self.written.append(value)


CHANNELS = [("ch1", "Pirani", "float", "mbar"), ("ch2", "Cathode", "float", "mbar")]


@pytest.fixture
def bench(qapp, monkeypatch):
    """(dashboard, manager, add) on a computer called "durga"; ``add(port, …)`` puts a
    Gauge there and returns its device id."""
    import socket

    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    monkeypatch.setattr(socket, "gethostname", lambda: "durga")
    engine = Engine()
    manager = DeviceManager([], engine=engine, registry=None)
    area = WorkspaceArea()
    area.resize(1000, 700)
    area.show()
    db = Dashboard(area, engine, manager)

    def add(port, name=TPG, **kw):
        dev = Gauge(port, name, **kw)
        manager.add_user_device(dev, user=False)
        db.refresh_ports()
        return dev.uuid
    yield db, manager, add
    manager.stop()
    db.shutdown()
    area.close()


def _remote(db, uid, name=TPG, host="labor1", port="COM6", sinks=()):
    db.add_remote_device(uid, name, CHANNELS, sinks, driver="tpg256a",
                         instance_id=f"tpg:{port}", hardware_id="TPG256A:FT1",
                         agent_id=f"ferrodac@{host}")


def _headers(panel):
    return {gid: g._btn.text() for gid, g in panel._groups.items()}


def _route_menu(panel, key):
    from qtpy.QtWidgets import QToolButton
    menu = next(b.menu() for b in panel._cards[key].findChildren(QToolButton)
                if b.menu() is not None)
    return [a.text() for a in menu.actions()]


@pytest.mark.ui
def test_sources_groups_by_device_with_its_own_gear_and_folding(bench):
    from ferrodac.ui.docks import SourcesPanel, _SourceCurateDialog
    db, manager, add = bench
    a, b = add("COM10"), add("COM6")
    db.add_panel("slider")
    opened = []
    sp = SourcesPanel(manager, db, on_config=opened.append)
    sp.show()
    assert _headers(sp) == {f"device:{b}": "TPG 256 A · COM6  (2)",        # 6 before 10
                            f"device:{a}": "TPG 256 A · COM10  (2)",
                            "input": "input  (1)"}
    assert list(sp._groups)[:2] == [f"device:{b}", f"device:{a}"]
    for did in (a, b):
        grp = sp._groups[f"device:{did}"]
        grp.tool_buttons[0].click()
        assert opened.pop().split("/")[0] == did               # each ⚙ opens its own device
        tip = grp._btn.toolTip()
        assert f"Device id: {did}" in tip and "Driver: test_same_name_gauge" in tip
        assert "Bench: durga" in tip and "Hardware id: TPG256A:COM" in tip
    sp._groups[f"device:{a}"]._btn.click()                     # fold one …
    db.set_display_name(f"{b}/ch1", "Chamber")
    sp.refresh()                                               # (a rebuild)
    assert sp._groups[f"device:{a}"]._body.isHidden()
    assert not sp._groups[f"device:{b}"]._body.isHidden()      # … not the other

    dlg = _SourceCurateDialog(db.source_ports(), [f"{a}/ch1"])
    from qtpy.QtWidgets import QCheckBox, QLabel, QWidget
    rows = [w.text() for w in dlg.findChildren(QWidget)
            if isinstance(w, (QLabel, QCheckBox))][1:]
    assert rows == ["TPG 256 A · COM6", "Cathode", "Chamber",
                    "TPG 256 A · COM10", "Cathode", "Pirani", "input", "Slider 1"]
    assert dlg.selected_keys() == [f"{a}/ch1"]
    dlg.deleteLater()
    sp.deleteLater()


@pytest.mark.ui
def test_every_flat_label_carries_what_tells_them_apart(bench):
    db, _m, add = bench
    a, b = add("COM6"), add("COM7")
    pids = {k: db.add_panel(k) for k in ("chart", "numeric", "bars")}
    for did in (a, b):
        for pid in pids.values():
            db.set_route(f"{did}/ch1", pid, True)
    want = ["Pirani · TPG 256 A (COM6)", "Pirani · TPG 256 A (COM7)"]
    keys = [f"{a}/ch1", f"{b}/ch1"]
    assert [db.source_names()[k] for k in keys] == want
    assert [db.export_sources()[k]["name"] for k in keys] == want
    chart = db.panel(pids["chart"])
    assert [chart._curves[k].name() for k in keys] == want
    assert [lab.text for _s, lab in chart._legend.items] == want
    assert [db.panel(pids["numeric"])._readouts[k]._name.text() for k in keys] == want
    ticks = db.panel(pids["bars"])._view.plot.getAxis("bottom")._tickLevels[0]
    assert [t[-7:] for _x, t in ticks] == [" (COM6)", " (COM7)"]
    assert all(t.startswith("Pir") for _x, t in ticks)
    assert sorted(db.sources_into(pids["chart"])) == want      # the Sinks dock's line


@pytest.mark.ui
def test_a_long_end_is_shown_in_narrow_places_too(bench, qapp):
    """A host name and a Linux port are long: no bar loses its name, a readout and a
    Sinks card take a second line, and a Sources header gives way before its ⚙."""
    from qtpy.QtGui import QImage, QPainter

    from ferrodac.ui.docks import SourcesPanel
    from ferrodac.ui.panels import BarsPanel, NumericPanel
    db, manager, add = bench
    a, b = add("/dev/ttyUSB0"), add("/dev/ttyUSB1")
    sp = SourcesPanel(manager, db)
    plain = sp._groups[f"device:{a}"].minimumSizeHint().width()
    _remote(db, "r1", host="Apparatnix")
    sp.refresh()
    head = sp._groups[f"device:{a}"]
    assert head._btn.text() == "TPG 256 A · durga, /dev/ttyUSB0  (2)"
    assert head.minimumSizeHint().width() <= plain
    keys = [f"{a}/ch1", f"{b}/ch1", "r1/ch1"]
    bars, readouts = BarsPanel(), NumericPanel()
    for panel, size in ((bars, (170, 420)), (readouts, (150, 420))):
        for key in keys:
            panel.add_source(key, db.source_port(key))
        panel.resize(*size)
        panel.show()
    qapp.processEvents()
    bars._redraw()                                              # (as every reading does)
    qapp.processEvents()
    axis = bars.plot.getAxis("bottom")
    img = QImage(10, 10, QImage.Format.Format_ARGB32)
    p = QPainter(img)
    texts = [t for _r, _f, t in axis.generateDrawSpecs(p)[2]]
    p.end()
    assert [t.rpartition(" (")[2] for t in texts] == [
        "durga, /dev/ttyUSB0)", "durga, /dev/ttyUSB1)", "Apparatnix)"]
    assert all(t.startswith("P") for t in texts)
    assert readouts.minimumSizeHint().width() <= 150
    for w in (bars, readouts, sp):
        w.deleteLater()


@pytest.mark.ui
def test_export_columns_say_which_device_not_a_number(bench, tmp_path):
    import csv

    import numpy as np

    from ferrodac.store.export import export_window
    db, _m, add = bench
    keys = [f"{add('COM6')}/ch1", f"{add('COM7')}/ch1"]
    sources = {k: v for k, v in db.export_sources().items() if k in keys}

    class Reader:
        def read_raw(self, key, _t0, _t1):
            return np.array([1.0, 2.0]), np.array([1.0, 1.0]) * (1 + keys.index(key))
    man = export_window(str(tmp_path), sources, Reader(), 0, 10)
    with open(tmp_path / "data.csv", encoding="utf-8-sig", newline="") as fh:
        head = next(csv.reader(fh))
    assert head[2:4] == ["Pirani · TPG 256 A (COM6) [mbar]",
                         "Pirani · TPG 256 A (COM7) [mbar]"]
    assert set(keys) <= {s["key"] for s in man["sources"]}     # the manifest's keys stay


@pytest.mark.ui
def test_route_menus_and_sinks_always_name_the_device(bench):
    from ferrodac.ui.docks import SinksPanel, SourcesPanel
    db, manager, add = bench
    add("COM6")
    slider = f"ui/{db.add_panel('slider')}"
    sp, sk = SourcesPanel(manager, db), SinksPanel(manager, db)

    def cards():
        from qtpy.QtWidgets import QLabel
        return sorted(t for c, p in sk._cards.values() if p.kind == "device"
                      for t in [c.findChildren(QLabel)[1].text()])
    assert _route_menu(sp, slider) == cards() == ["Setpoint · TPG 256 A"]     # no clash
    b = add("COM7")
    _remote(db, "r1", sinks=[Sink("sp", "Setpoint", SinkKind.SETPOINT)])
    sp.refresh()
    sk._rebuild()
    want = ["Setpoint · TPG 256 A (durga, COM6)", "Setpoint · TPG 256 A (durga, COM7)",
            "Setpoint · TPG 256 A (labor1)"]
    assert _route_menu(sp, slider) == cards() == want
    key = next(k for k, t in db.compatible_sinks(slider) if t == want[1])
    assert key == f"{b}#sp"                                    # the text leads to the device
    sp.deleteLater()
    sk.deleteLater()


@pytest.mark.ui
def test_nothing_changes_without_a_clash(bench):
    from ferrodac.ui.docks import SourcesPanel
    db, manager, add = bench
    a, b = add("COM6"), add("COM7", "Load lock gauge")
    _remote(db, "r1", "Lab gauge")
    sp = SourcesPanel(manager, db)
    assert list(_headers(sp).values()) == ["TPG 256 A  (2)", "Load lock gauge  (2)",
                                           "Lab gauge  (2)"]
    assert {g._btn.toolTip() for g in sp._groups.values()} == {""}
    assert [db.source_names()[k] for k in (f"{a}/ch1", f"{b}/ch1", "r1/ch1")] == [
        "Pirani · TPG 256 A", "Pirani · Load lock gauge", "Pirani · Lab gauge"]
    assert db.label_tails() == set() and db.clashing_devices() == {}
    sp.deleteLater()


@pytest.mark.ui
def test_ports_never_depend_on_what_names_them(bench):
    """What tells a device apart is text: a descriptor without the optional fields, or
    a journal that cannot be read, costs no device its ports."""
    import types
    db, manager, _add = bench
    bare = types.SimpleNamespace(uuid="psu", instance_id="psu", name="PSU", sinks=[],
                                 sources=[Source("v", "V", "V")])
    manager.active_descriptors = lambda: [bare]
    db.refresh_ports()
    assert db.source_names() == {"psu/v": "V · PSU"}

    def unreadable(_desc):
        raise ValueError("bad journal")
    db._asset_tag = unreadable
    db.refresh_ports()
    assert db.source_port("psu/v").online


@pytest.mark.ui
def test_a_label_does_not_change_when_a_device_goes_away_or_is_hidden(bench):
    """Clashes count every known device: offline, curated out, hidden, or only recorded."""
    db, manager, add = bench
    a, b = add("COM6"), add("COM7")
    _remote(db, "r1")
    names = db.source_names()
    assert names["r1/ch1"] == "Pirani · TPG 256 A (labor1)"
    db.set_remote_offline("r1")                                 # the colleague disconnects
    db.set_source_lens([f"{a}/ch1"])                            # only one is curated
    assert db.source_names() == names
    # one is unplugged: its channels stay as recorded ones. The store's record has no
    # port of its own, and the label still says what it said
    db._historic_sources = lambda: [(f"{b}/ch1", "Pirani", TPG, "mbar", "float")]
    db._historic_devices = lambda: {b: {"name": TPG, "driver": "", "instance_id": "x"}}
    manager.remove("tpg:COM7")
    db.refresh_ports()
    assert db.source_port(f"{b}/ch1").kind == "historic"
    assert db.source_names()[f"{b}/ch1"] == names[f"{b}/ch1"]
    assert db.source_names()[f"{a}/ch1"] == names[f"{a}/ch1"]


@pytest.mark.ui
def test_removing_one_does_not_rename_the_other_for_good(bench):
    """Remove on a device first recorded in this session: the store's record of it is
    read off the GUI thread, so it has no port at all for a moment, and its record does
    not say which port it had. The one that stays keeps its label all the same."""
    db, manager, add = bench
    a, b = add("COM6"), add("COM7")
    names = db.source_names()
    recorded: dict = {}
    db._historic_sources = lambda: [(f"{d}/{s}", ch, TPG, "mbar", "float")
                                    for d in recorded for s, ch in (("ch1", "Pirani"),
                                                                    ("ch2", "Cathode"))]
    db._historic_devices = lambda: recorded
    manager.remove("tpg:COM7")
    db.refresh_ports()
    assert db.source_port(f"{b}/ch1") is None
    recorded[b] = {"name": TPG, "driver": "", "instance_id": "x"}    # the store answers
    db.refresh_ports()
    assert db.source_port(f"{b}/ch1").kind == "historic"
    assert db.source_names() == names
    assert names[f"{a}/ch1"] == "Pirani · TPG 256 A (COM6)"


@pytest.mark.ui
def test_a_recorded_device_is_told_apart_from_its_record(bench):
    """After a restart the unplugged one is known from the store only."""
    db, _m, add = bench
    a = add("COM6")
    db._historic_sources = lambda: [("old/ch1", "Pirani", TPG, "mbar", "float")]
    db._historic_devices = lambda: {"old": {
        "name": TPG, "driver": "tpg256a", "instance_id": "tpg:COM9", "serial": "TPG256A:Z"}}
    db.refresh_ports()
    assert [db.source_names()[k] for k in (f"{a}/ch1", "old/ch1")] == [
        "Pirani · TPG 256 A (COM6)", "Pirani · TPG 256 A (COM9)"]


@pytest.mark.ui
def test_a_clash_that_comes_and_goes_renames_the_curve_in_place(bench):
    """A second device of the name appears: the chart's label follows at once, with the
    curve, its data and the legend's order kept. A rename ends the clash, and the
    user's own names are never touched."""
    db, manager, add = bench
    backfills = []
    db._on_display = lambda key, _panel: backfills.append(key)
    a = add("COM6")
    pid = db.add_panel("chart")
    db.set_route(f"{a}/ch1", pid, True)
    db.set_route(f"{a}/ch2", pid, True)
    chart = db.panel(pid)
    curve, label = chart._curves[f"{a}/ch1"], chart._legend.items[0][1]
    width = chart._legend.boundingRect().width()
    backfills.clear()
    _remote(db, "r1")
    assert chart._curves[f"{a}/ch1"] is curve and backfills == []
    assert [lab.text for _s, lab in chart._legend.items] == [
        "Pirani · TPG 256 A (durga)", "Cathode · TPG 256 A (durga)"]
    assert chart._legend.items[0][1] is label
    assert chart._legend.boundingRect().width() > width         # the box grew with it
    db.set_display_name(f"{a}/ch1", "Load lock")                # the project's name for it
    assert curve.name() == "Load lock · TPG 256 A (durga)"
    manager.rename("tpg:COM6", "My gauge")                      # the user's name wins
    db.refresh_ports()
    assert curve.name() == "Load lock · My gauge"
    assert db.source_names()["r1/ch1"] == "Pirani · TPG 256 A"  # no clash any more
    manager.rename("tpg:COM6", TPG)
    db.refresh_ports()
    _remote(db, "r1", "Lab gauge")                              # its own bench renames it
    assert db.source_names()["r1/ch1"] == "Pirani · Lab gauge"
    assert curve.name() == "Load lock · TPG 256 A"


@pytest.mark.ui
def test_a_channel_bound_before_the_labels_are_worked_out_is_renamed(bench):
    """A layout restored before the hub names a colleague's device has the route first
    and the port later. Whichever comes first then, the chart taking the port or the
    labels, the legend says which device it is."""
    db, _m, add = bench
    add("COM6")
    pid = db.add_panel("chart")
    db._routes["r1/ch1"] = {pid}                                # as a restore leaves it
    label_sync = db._sync_device_labels

    def bind_first():
        db._apply_route("r1/ch1", pid)
        label_sync()
    db._sync_device_labels = bind_first
    _remote(db, "r1")
    chart = db.panel(pid)
    assert [lab.text for _s, lab in chart._legend.items] == ["Pirani · TPG 256 A (labor1)"]
    assert chart._curves["r1/ch1"].name() == db.source_names()["r1/ch1"]


@pytest.mark.ui
def test_a_plugin_widget_that_cannot_rename_gets_the_source_again(bench):
    db, _m, add = bench
    a = add("COM6")
    pid = db.add_panel("numeric")
    db.set_route(f"{a}/ch1", pid, True)
    calls = []

    class Plugin:                                               # the public Widget contract
        def add_source(self, key, source):
            calls.append(("add", key, source.label))

        def remove_source(self, key):
            calls.append(("remove", key))
    db._sinks[pid].panel = Plugin()
    _remote(db, "r1")
    assert calls == [("remove", f"{a}/ch1"), ("add", f"{a}/ch1", "Pirani · TPG 256 A (durga)")]


@pytest.mark.ui
def test_channels_only_the_hub_knows_group_per_device(bench):
    from ferrodac.ui.docks import SourcesPanel
    db, manager, add = bench
    a = add("COM6")
    hub = [("u2/p", "Pressure", "", "mbar", "float"), ("u1/t", "Temperature", "", "K", "float"),
           ("u1/p", "Pressure", "", "mbar", "float")]
    db._historic_sources = lambda: [*hub, (f"{a}/old", "Old", "", "mbar", "float")]
    db.refresh_ports()
    sp = SourcesPanel(manager, db)
    sp._hide_offline.setChecked(False)
    assert _headers(sp) == {
        f"device:{a}": "TPG 256 A  (3)",                        # a known device's stay with it
        "device:u1": "Unknown device #1  (2)", "device:u2": "Unknown device #2  (1)"}
    assert "Device id: u1" in sp._groups["device:u1"]._btn.toolTip()
    assert db.source_names()["u1/p"] == "Pressure"              # a flat label as before
    db._historic_sources = lambda: [*hub, ("ui/slider9", "Slider 9", "", "", "float")]
    db.refresh_ports()                                          # an input of an old layout
    sp.refresh()                                                # is no device: not numbered
    assert _headers(sp)["Unknown device"] == "Unknown device  (1)"
    assert _headers(sp)["device:u2"] == "Unknown device #2  (1)"
    db._historic_sources = lambda: hub[:1]                      # one: nothing to number
    db.refresh_ports()
    sp.refresh()
    assert _headers(sp)["device:u2"] == "Unknown device  (1)"
    sp.deleteLater()


# -- the whole window -------------------------------------------------------------------
def _until(qapp, cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    return cond()


@pytest.fixture
def window(qapp, make_window, monkeypatch, tmp_path):
    """(window, id of the gauge on COM6, id of the one on COM7) on "durga", with a
    journal of its own (the session's config folder is shared by every test)."""
    import socket

    from ferrodac.core.devicemeta import DeviceMeta
    monkeypatch.setattr(socket, "gethostname", lambda: "durga")
    w = make_window()
    w._devmeta = DeviceMeta(str(tmp_path / "device_meta.json"))
    ids = []
    for port in ("COM6", "COM7"):
        dev = Gauge(port, adapter=f"FT-{port}")
        w.manager.add_user_device(dev, user=False)
        ids.append(dev.uuid)
    w.dashboard.refresh_ports()
    yield w, *ids
    w.close()


@pytest.mark.ui
def test_a_typed_asset_tag_is_used_at_once(window):
    w, a, b = window
    meta = w._device_meta()
    meta.set("TPG256A:FT-COM6", {"asset_tag": "LAB-1"})
    w._on_device_meta_saved()
    assert w.dashboard.source_names()[f"{a}/ch1"] == "Pirani · TPG 256 A (COM6)"   # one only
    meta.set("TPG256A:FT-COM7", {"asset_tag": "LAB-2"})
    w._on_device_meta_saved()                                   # (the dialog's on_saved)
    assert [w.dashboard.source_names()[f"{d}/ch1"] for d in (a, b)] == [
        "Pirani · TPG 256 A (LAB-1)", "Pirani · TPG 256 A (LAB-2)"]
    _remote(w.dashboard, "r1")                                  # a colleague's: untagged
    assert [w.dashboard.source_names()[f"{d}/ch1"] for d in (a, b, "r1")] == [
        "Pirani · TPG 256 A (durga, LAB-1)", "Pirani · TPG 256 A (durga, LAB-2)",
        "Pirani · TPG 256 A (labor1)"]


@pytest.mark.ui
def test_an_asset_tag_set_through_the_api_is_used_at_once(window, monkeypatch):
    import types

    from ferrodac.ui.appcontrol import build_control_surface
    w, a, b = window
    monkeypatch.setattr(w, "_gui_bridge", types.SimpleNamespace(     # (this IS the GUI
        post_and_wait=lambda fn, **_kw: fn()))                       # thread: run inline)
    surface = build_control_surface(w)
    for iid, tag in (("tpg:COM6", "LAB-1"), ("tpg:COM7", "LAB-2")):
        surface.dispatch("device.set_meta", {"instance_id": iid, "asset_tag": tag},
                         scope="control")
    assert [w.dashboard.source_names()[f"{d}/ch1"] for d in (a, b)] == [
        "Pirani · TPG 256 A (LAB-1)", "Pirani · TPG 256 A (LAB-2)"]


@pytest.mark.ui
def test_where_a_wrong_pick_writes_to_the_wrong_device(window, monkeypatch):
    """The saved-outputs and failed-write messages, the journal's title (the asset tag
    is typed there) and the Devices window's cards (Configure, Remove)."""
    from qtpy.QtWidgets import QLabel

    from ferrodac.ui.docks import DeviceCard
    w, _a, b = window
    saved = {"tpg:COM6": 3e-4, "tpg:COM7": 5e-2}
    monkeypatch.setattr(w.manager, "saved_outputs",
                        lambda iid: [("sp", "Setpoint", saved[iid], 0.0)])
    w._saved_notice_ids = list(saved)
    w._show_saved_outputs_notice()
    line = w.statusBar().currentMessage()
    assert "TPG 256 A · COM6 (sp=0.0003 mbar); TPG 256 A · COM7 (sp=0.05 mbar)" in line
    w._on_device_op_failed("tpg:COM7", "write", "no answer")
    assert "TPG 256 A · COM7: write failed" in w.statusBar().currentMessage()
    dlg = w._open_device_meta("tpg:COM7")
    assert dlg.windowTitle() == "Notes & journal — TPG 256 A · COM7"
    dlg.close()

    w._open_devices()
    panel = w._devices_win.panel

    def cards(layout):
        items = [layout.itemAt(i).widget() for i in range(layout.count())]
        return [(c.desc.instance_id, [x.text() for x in c.findChildren(QLabel, "WhichDevice")])
                for c in items if isinstance(c, DeviceCard)]
    assert cards(panel._active_layout) == [("tpg:COM6", ["COM6"]), ("tpg:COM7", ["COM7"])]
    _remote(w.dashboard, "r1")                                  # it follows at once
    assert cards(panel._active_layout) == [("tpg:COM6", ["durga, COM6"]),
                                           ("tpg:COM7", ["durga, COM7"])]
    theirs = DeviceDescriptor("tpg:COM6", "tpg256a", TPG, Interface("hub", {}))
    monkeypatch.setattr(w.hub, "active_remote", lambda: {"ferrodac@labor1": [("r1", theirs)]})
    panel._rebuild_remote()
    assert cards(panel._remote_layout) == [("tpg:COM6", ["labor1"])]
    w.dashboard.remove_remote_device("r1")
    w.manager.rename("tpg:COM6", "Load lock gauge")             # no clash: as before
    w.dashboard.refresh_ports()
    assert [c[1] for c in cards(panel._active_layout)] == [[], []]
    w._devices_win.close()


@pytest.mark.ui
def test_events_dialogs_and_report_macros_name_the_device(window, qapp):
    from ferrodac_contract.v1 import data_plane_pb2 as pb
    w, a, b = window
    dev = pb.DeviceDescriptor(uuid="r1", instance_id="tpg:COM6", name=TPG, driver="tpg256a",
                              hardware_id="TPG256A:FT1", online=True,
                              agent_id="ferrodac@labor1")
    dev.sources.add(id="ch1", name="Pirani", unit="mbar")
    for uid in (a, "r1"):
        w.dashboard.markers.add(time.time(), "Alarm", origin_kind="device", origin_id=uid)
    ev = w.events_panel
    ev.set_show_all(True)
    ev._sync()                                                  # (builds the axis list)
    ev._axis_box.setCurrentIndex(ev._axis_box.findData("device"))
    before = {v: cb.text() for v, cb in ev._filter_rows.items()}
    assert before.get(a) == "TPG 256 A · COM6  (1)"
    w.hub._on_catalog_gui("ADDED", dev)                         # the colleague's comes up
    assert ev._dirty                                            # (a hidden list catches up …
    ev._sync()                                                  # … when it is shown)
    assert {v: cb.text() for v, cb in ev._filter_rows.items()} == {
        a: "TPG 256 A · durga, COM6  (1)", "r1": "TPG 256 A · labor1  (1)"}
    assert w._device_name_for(b) == "TPG 256 A · durga, COM7"   # an operator request

    table = w._device_journal_markdown()                        # /dev
    assert "| TPG 256 A · durga, COM6 |" in table and "| TPG 256 A · durga, COM7 |" in table
    assert "TPG 256 A · durga, COM6, TPG 256 A · durga, COM7" in w._run_meta_markdown()

    from qtpy.QtWidgets import QLabel, QLineEdit
    for key, title in ((f"{b}/ch1", "TPG 256 A · durga, COM7"),
                       ("r1/ch1", "TPG 256 A · labor1   ·   hub device")):
        w._open_source_config(key)                              # the header's ⚙
        dlg = list(w._dialogs.values())[-1]
        assert title in [x.text() for x in dlg.findChildren(QLabel)]
        assert TPG in [x.text() for x in dlg.findChildren(QLineEdit)]   # the name itself
        dlg.close()


@pytest.mark.ui
def test_the_timeline_never_cuts_what_tells_them_apart(window, qapp):
    from qtpy.QtWidgets import QStyleOptionViewItem
    w, a, b = window
    if w.resolver is None:
        pytest.skip("durable store unavailable")
    w.dashboard.set_display_name(f"{a}/ch1", "Main chamber upper Pirani gauge")
    w.dashboard.set_display_name(f"{b}/ch1", "Main chamber upper Pirani gauge")
    w._open_timeline()
    tl = w._timeline_win
    tl._show_all = True
    tl._rebuild_sources()
    keys = [f"{a}/ch1", f"{b}/ch1"]
    assert _until(qapp, lambda: len(tl.ribbon.gutter_names()) >= 4)
    ribbon = [n for n in tl.ribbon.gutter_names() if n.startswith("Main")]
    assert len(set(ribbon)) == 2 and all("…" in n for n in ribbon)       # cut …
    assert {n[-7:] for n in ribbon} == {" (COM6)", " (COM7)"}             # … not there
    lst = tl._src_list
    drawn = {}
    for i in range(lst.count()):
        opt = QStyleOptionViewItem()
        lst.initViewItemOption(opt)
        index = lst.model().index(i, 0)
        lst.itemDelegate().initStyleOption(opt, index)
        drawn[lst.item(i).data(256)] = opt.text.split("\u2028")
        assert lst.sizeHintForIndex(index).width() <= lst.viewport().width()
    for key, tail in zip(keys, ("(COM6)", "(COM7)"), strict=True):
        name, last = drawn[key]                 # too long to share a line with the port
        assert name.startswith("Main") and "…" in name and last == tail
    assert len(drawn[f"{a}/ch2"]) == 1 and drawn[f"{a}/ch2"][0].endswith(" (COM6)")
    assert lst.item(0).toolTip()                                # the whole name on hover
    tl._add_track(keys[0])
    axis = tl._charts[keys[0]].getPlotItem().getAxis("left").labelText
    device, channel = axis.split("<br>")
    assert device.endswith("(COM6)") and channel.startswith("M") and "…" in channel
    tl.close()


@pytest.mark.ui
def test_a_stored_twin_counts_as_soon_as_the_store_names_it(window, qapp):
    """The real path from the store's provenance record to a label."""
    w, a, _b = window
    if w.store_writer is None:
        pytest.skip("durable store unavailable")
    st = w.store_writer.store
    st.add_source("old/ch1", name="Pirani", unit="mbar")
    rec = {"name": TPG, "driver": "tpg256a", "instance_id": "tpg:COM9",
           "serial": "TPG256A:FT-OLD", "uuid": "old"}
    st.put_device("old", rec)
    for field, value in rec.items():
        st.emit_device_meta("old", 0.0, field, value)
    w.dashboard.refresh_ports()
    assert _until(qapp, lambda: w.dashboard.source_names().get("old/ch1")
                  == "Pirani · TPG 256 A (COM9)"), w.dashboard.source_names()
    assert w._timeline_sources()["old/ch1"] == "Pirani · TPG 256 A (COM9)"
