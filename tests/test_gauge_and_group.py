"""The needle gauge and the group box (user request 2026-12-01, v1.1.0).

Gauge: one scalar source on an analogue dial — zones grammar, feed with the time
guard, no-data / stale rendering, config and state round trips, painting.
Group box: a nested workspace area — panels are homed in it, move in and out, a
layout export/import keeps the membership and the inner arrangement, removing a
group returns its children to the top level, edit mode reaches the inner area,
and the settings dialog offers 'Place in'."""

import time
import types

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui

T = 1.7e9


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _reading(key, t, value, status=0):
    return types.SimpleNamespace(key=key, t=t, value=value, status=status)


# -- gauge -----------------------------------------------------------------------------

def test_zones_grammar_round_trips_and_skips_junk():
    from ferrodac.ui.panels import format_zones, parse_zones
    zones = parse_zones("0..1200:blue, 1200-1500:green, -80..0:#123456, 90..60:red, junk, 1..2:nocolour")
    assert zones == [(0.0, 1200.0, "#4f8cff"), (1200.0, 1500.0, "#3ecf6e"),
                     (-80.0, 0.0, "#123456"), (60.0, 90.0, "#ef4444")]
    assert format_zones(zones) == "0..1200:blue, 1200..1500:green, -80..0:#123456, 60..90:red"
    assert parse_zones(format_zones(zones)) == zones
    assert parse_zones("") == [] and parse_zones("1e3..2e3:amber") == [(1000.0, 2000.0, "#f0b429")]


def test_gauge_is_registered_single_bind_and_follows_its_source(qapp):
    from ferrodac.ui.panels import PANEL_TYPES, GaugePanel
    assert PANEL_TYPES["gauge"] == ("Gauge", GaugePanel)
    assert GaugePanel.single_bind and "float" in GaugePanel.accepts
    g = GaugePanel()
    g.set_display_name("Rotor speed")
    g.add_source("dev/speed", types.SimpleNamespace(name="speed", label="Rotor speed",
                                                     unit="Hz", dtype="float"))
    assert g.face.title == "Rotor speed" and g.face.unit == "Hz"
    g.feed([_reading("dev/other", T, 5.0), _reading("dev/speed", T + 1, 1234.5)])
    assert g.face.value == 1234.5 and not g.face.stale
    g.feed([_reading("dev/speed", T, 1.0)])                     # older: dropped
    assert g.face.value == 1234.5
    g.feed([_reading("dev/speed", T + 2, 1300.0, status=2)])    # flagged: shown dim
    assert g.face.value == 1300.0 and g.face.stale
    g.feed([_reading("dev/speed", T + 3, float("nan"))])        # no data
    assert g.face.value is None
    g.clear_history()
    g.feed([_reading("dev/speed", T, True)])                    # a bool source: 0/1
    assert g.face.value == 1.0
    g.remove_source("dev/speed")
    assert g.face.value is None and g.face.unit == ""
    g.feed([_reading("dev/speed", T + 9, 7.0)])                 # unrouted: ignored
    assert g.face.value is None
    g.deleteLater()


def test_gauge_config_and_state_round_trip_and_paint(qapp):
    from ferrodac.ui.panels import GaugePanel
    g = GaugePanel()
    g.resize(260, 260)
    g.show()
    keys = [f[0] for f in g.config_fields()]
    assert keys == ["name", "min", "max", "step", "decimals", "zones", "marker"]
    g.apply_config({"name": "Motor power", "min": 0, "max": 120, "step": 20, "decimals": 0,
                    "zones": "0..80:green, 80..120:amber", "marker": "80"})
    f = g.face
    assert (f.vmin, f.vmax, f.step, f.decimals, f.marker) == (0.0, 120.0, 20.0, 0, 80.0)
    assert f.zones == [(0.0, 80.0, "#3ecf6e"), (80.0, 120.0, "#f0b429")]
    assert f.major_step() == 20.0 and f._angle(0) == 225.0 and f._angle(120) == -45.0
    st = g.state()
    assert st == {"min": 0.0, "max": 120.0, "step": 20.0, "decimals": 0,
                  "zones": "0..80:green, 80..120:amber", "marker": 80.0}
    other = GaugePanel()
    other.set_state(st)
    assert other.state() == st
    g.apply_config({"min": 5, "max": 5, "step": 0, "marker": "   ", "decimals": 2,
                    "zones": ""})                                  # degenerate input
    assert f.vmax == 6.0 and f.marker is None and f.major_step() == 0.2   # a 1-2-5 step
    for lo, hi, want in ((0, 100, 20), (0, 1500, 200), (0, 120, 20), (-80, 0, 10), (0, 1, 0.2)):
        f.vmin, f.vmax = float(lo), float(hi)
        assert f.major_step() == pytest.approx(want), (lo, hi)
    g.add_source("k", types.SimpleNamespace(name="p", label="p", unit="W", dtype="float"))
    g.feed([_reading("k", T, 64.25)])
    pm = g.grab()                                                  # paints without error
    assert not pm.isNull() and pm.width() == 260
    img = pm.toImage()
    assert img.pixelColor(130, 130).name() != img.pixelColor(2, 2).name()   # a face was drawn
    g.close()
    other.deleteLater()


# -- group box -------------------------------------------------------------------------

def _dash():
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    manager = DeviceManager([], engine=engine, registry=None)
    area = WorkspaceArea()
    area.resize(900, 600)
    area.show()
    return Dashboard(area, engine, manager), area


def test_group_homes_panels_and_moves_them_in_and_out(qapp):
    from ferrodac.ui.panels import PANEL_TYPES
    from ferrodac.ui.workspace import GroupPanel
    assert PANEL_TYPES["group"] == ("Group box", GroupPanel)
    dash, area = _dash()
    try:
        gid = dash.add_panel("group")
        grp = dash.panel(gid)
        assert isinstance(grp, GroupPanel) and grp in area._docks
        assert not grp.area.isWindow()                           # embedded, not a window
        a = dash.add_panel("gauge", group=gid)
        b = dash.add_panel("numeric")
        assert dash.group_of(a) == gid and dash.group_of(b) is None
        assert dash.panel(a) in grp.area._docks and dash.panel(a) not in area._docks
        assert gid not in dash._sinks and a in dash._sinks       # the group has no port
        assert dash.move_panel(b, gid) and dash.group_of(b) == gid
        assert dash.panel(b) in grp.area._docks and dash.panel(b) not in area._docks
        assert dash.panel(b) in grp.area._gears and dash.panel(b) not in area._gears
        assert not dash.move_panel(b, gid)                       # already there
        assert dash.move_panel(a, None) and dash.group_of(a) is None
        assert dash.panel(a) in area._docks
        g2 = dash.add_panel("group")
        assert not dash.move_panel(g2, gid)                      # groups do not nest
        with pytest.raises(ValueError):
            dash.add_panel("group", group=gid)
        assert not dash.move_panel(a, "nobody")
    finally:
        area.close()


def test_group_layout_round_trip_and_removal_returns_children(qapp):
    from ferrodac.ui.workspace import GroupPanel
    dash, area = _dash()
    try:
        gid = dash.add_panel("group", title="Turbo")
        a = dash.add_panel("gauge", group=gid, title="Speed")
        b = dash.add_panel("numeric", group=gid)
        c = dash.add_panel("chart")
        dash.panel(a).apply_config({"min": 0, "max": 1500})
        data = dash.export_layout()
        by_id = {p["id"]: p for p in data["panels"]}
        assert by_id[a]["group"] == gid and by_id[b]["group"] == gid
        assert "group" not in by_id[c] and "group" not in by_id[gid]
        assert by_id[gid]["state"]["dock"]                       # the inner arrangement
        # grouped entries listed BEFORE their group still restore into it
        data["panels"].sort(key=lambda p: 0 if p.get("group") else 1)
        dash.import_layout(data)
        assert set(dash._panels) == {gid, a, b, c}
        grp = dash.panel(gid)
        assert isinstance(grp, GroupPanel) and grp.title == "Turbo"
        assert dash.group_of(a) == gid and dash.group_of(b) == gid and dash.group_of(c) is None
        assert dash.panel(a) in grp.area._docks and dash.panel(a).face.vmax == 1500.0
        assert not dash.restore_problems()
        # a missing group: the child lands at the top level, with a problem noted
        orphan = {"panels": [{"id": "x-1", "kind": "numeric", "title": "X", "group": "gone"}],
                  "routes": {}}
        dash.import_layout(orphan)
        assert dash.panel("x-1") in area._docks and dash.group_of("x-1") is None
        assert any("gone" in p for p in dash.restore_problems())
        # removing a group keeps its children, now at the top level
        dash.import_layout(data)
        dash.remove_panel(gid)
        assert gid not in dash._panels and {a, b, c} <= set(dash._panels)
        assert dash.panel(a) in area._docks and dash.group_of(a) is None
        dash.clear_layout()
        assert not dash._panels and not dash._group_of
    finally:
        area.close()


def test_edit_mode_reaches_the_inner_area_and_configure_offers_place_in(qapp, monkeypatch):
    from ferrodac.ui import workspace
    dash, area = _dash()
    try:
        gid = dash.add_panel("group", title="Turbo")
        grp = dash.panel(gid)
        a = dash.add_panel("gauge")
        dash.set_edit_mode(True)
        assert area._edit and grp.area._edit and grp._head.isHidden()
        dash.set_edit_mode(False)
        assert not grp.area._edit and not grp._head.isHidden()
        seen = {}

        class FakeDialog:
            def __init__(self, title, fields, parent, on_export=None):
                seen["fields"] = fields

            def exec(self):
                return 1

            def values(self):
                return {"name": "Speed", "min": 0.0, "max": 1500.0, "step": 0.0,
                        "decimals": 1, "zones": "", "marker": "", "__group": gid}

        monkeypatch.setattr(workspace, "PanelConfigDialog", FakeDialog)
        dash._configure_panel(dash.panel(a))
        place = [f for f in seen["fields"] if f[0] == "__group"]
        assert place and place[0][4]["options"] == [("", "(top level)"), (gid, "Turbo")]
        assert dash.group_of(a) == gid and dash.panel(a).title == "Speed"
        assert grp.area._docks[dash.panel(a)].windowTitle() == "Speed"
        seen.clear()
        dash._configure_panel(grp)                                 # a group gets no 'Place in'
        assert not any(f[0] == "__group" for f in seen["fields"])
    finally:
        area.close()
