"""Channel display names (user request #11): a project relabels a channel, every
display follows (the Sources card, chart legends, the Timeline's names), the device
keeps its own name and data, tags and routes stay keyed. The Sources panel carries
the DEVICE's ⚙ on its header and each CHANNEL's ⚙ on its card."""

import json
import os
import tempfile

import pytest


def _dash():
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    manager = DeviceManager([], engine=engine, registry=None)
    area = WorkspaceArea()
    area.resize(900, 600)
    area.show()
    return Dashboard(area, engine, manager), area, manager


@pytest.mark.ui
def test_relabel_renames_the_port_and_its_chart_legend(qapp):
    from ferrodac.ui.workspace import SourcePort
    db, area, _m = _dash()
    try:
        db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
        pid = db.add_panel("chart")
        db.set_route("dev/a", pid, True)
        chart = db.panel(pid)
        assert chart._curves["dev/a"].name() == "A · Dev"
        db.set_display_name("dev/a", "Chamber")
        p = db.source_port("dev/a")
        assert (p.name, p.given, p.label) == ("Chamber", "A", "Chamber · Dev")
        assert db.source_names()["dev/a"] == "Chamber · Dev"       # the Timeline's names
        assert chart._curves["dev/a"].name() == "Chamber · Dev"    # legend re-bound
        assert db.routed("dev/a") == {pid}                          # the route is untouched
        assert db.display_names() == {"dev/a": "Chamber"}
        db.set_display_name("dev/a", "  ")                          # blank = device name
        assert (p.name, p.given) == ("A", "")
        assert chart._curves["dev/a"].name() == "A · Dev"
        assert db.display_names() == {}
    finally:
        area.close()


@pytest.mark.ui
def test_relabels_hold_across_a_port_refresh_and_follow_the_project(qapp):
    db, area, _m = _dash()
    try:
        db.set_display_names({"u1/s": "Pressure", "gone/x": "unused", "u1/t": "  "})
        db.add_remote_device("u1", "Remote PSU", [("s", "raw", "float", "mbar"),
                                                  ("t", "temp", "float", "K")])
        p = db.source_port("u1/s")
        assert (p.name, p.given, p.origin) == ("Pressure", "raw", "Remote PSU")
        assert db.source_port("u1/t").name == "temp"                # a blank is no relabel
        db.add_remote_device("u1", "Remote PSU", [("s", "raw2", "float", "mbar")])  # refresh
        assert (p.name, p.given) == ("Pressure", "raw2")   # the relabel holds, given follows
        db.set_display_names({})                           # another project: no names
        assert (p.name, p.given) == ("raw2", "")
        db.set_display_names({"u1/s": "Pressure"})
        assert (p.name, p.given) == ("Pressure", "raw2")
    finally:
        area.close()


@pytest.mark.ui
def test_sources_panel_device_gear_on_the_header_channel_gear_on_the_card(qapp):
    from ferrodac.ui.docks import SourcesPanel
    from ferrodac.ui.workspace import SourcePort
    db, area, manager = _dash()
    try:
        db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
        db._sources["dev/b"] = SourcePort("dev/b", "B", "float", "K", "Dev", "device")
        db.set_display_name("dev/a", "Chamber")
        db.add_panel("slider")                        # a virtual input: its own group
        opened, settings = [], []
        sp = SourcesPanel(manager, db, on_config=opened.append, on_settings=settings.append)
        grp = sp._groups["device:dev"]                 # (a device's group is keyed by its id)
        assert [b.text() for b in grp.tool_buttons] == ["⚙"]      # ONE device ⚙, on the header
        grp.tool_buttons[0].click()
        assert opened and opened[0].startswith("dev/")             # the device, via its key
        card = sp._cards["dev/a"]
        assert card.name_label.text() == "Chamber"
        assert "A" in card.name_label.toolTip()                    # the device's name, kept
        assert sp._cards["dev/b"].name_label.toolTip() == ""
        card.settings_button.click()                               # the channel's own ⚙
        assert settings == ["dev/a"]
        inputs = [g for o, g in sp._groups.items() if o != "device:dev"]
        assert inputs and all(g.tool_buttons == [] for g in inputs)   # no device ⚙ there
        assert all(c.settings_button is None for k, c in sp._cards.items()
                   if k.startswith("ui/"))                         # inputs are named by their panel
        sp.deleteLater()
    finally:
        area.close()


@pytest.mark.ui
def test_channel_settings_dialog_name_semantics(qapp):
    from ferrodac.ui.docks import SourceSettingsDialog
    from ferrodac.ui.workspace import SourcePort
    dlg = SourceSettingsDialog(SourcePort("dev/a", "A", "float", "K", "Dev", "device"))
    assert dlg._name.text() == "" and dlg._name.placeholderText() == "A"
    assert not dlg._reset.isEnabled()                      # nothing to return to yet
    dlg._name.setText("  Chamber ")
    assert dlg.name() == "Chamber"
    dlg._name.setText("A")                                 # the device's own name = no relabel
    assert dlg.name() == ""
    dlg.deleteLater()
    dlg = SourceSettingsDialog(
        SourcePort("dev/a", "Chamber", "float", "K", "Dev", "device", given="A"))
    assert dlg._name.text() == "Chamber" and dlg._reset.isEnabled()
    dlg._reset.click()                                     # "Use device name" accepts with ""
    assert dlg.result() == 1 and dlg.name() == ""
    dlg.deleteLater()


@pytest.mark.ui
def test_window_applies_the_project_names_and_stores_a_rename(qapp, make_window, monkeypatch):
    import ferrodac.ui.docks as docks
    w = make_window()
    try:
        mgr = w._project_mgr
        w.dashboard.add_remote_device("u1", "Remote", [("a", "A", "float", "K")])
        p = mgr.track(tempfile.mkdtemp(), "Experiment 1")
        p.set_source_name("u1/a", "Chamber")
        w._switch_project(p.id)
        assert w.dashboard.source_port("u1/a").name == "Chamber"   # the project's names apply

        class Dlg:                                     # the ⚙ dialog answers "Pressure"
            def __init__(self, port, parent=None, **_kw):
                assert port.key == "u1/a" and port.given == "A"
            def exec(self):
                return 1
            def name(self):
                return "Pressure"
            def color(self):                           # the colour left as it was
                return ""
        monkeypatch.setattr(docks, "SourceSettingsDialog", Dlg)
        w._open_source_settings("u1/a")
        assert w.dashboard.source_port("u1/a").name == "Pressure"
        with open(os.path.join(p.path, "source_names.json"), encoding="utf-8") as fh:
            assert json.load(fh) == {"names": {"u1/a": "Pressure"}}
        did = next(pp.id for pp in mgr.projects() if pp.name == "Default")
        w._switch_project(did)                          # the other project: the device's name
        assert w.dashboard.source_port("u1/a").name == "A"
        assert not os.path.exists(os.path.join(mgr.active.path, "source_names.json"))
    finally:
        w.close()
