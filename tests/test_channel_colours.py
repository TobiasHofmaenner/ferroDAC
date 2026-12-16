"""Channel colours fixed per project (DESIGN §8.5.13 Q-A5, §8.2): up to 1.4.2 every
bench coloured channels in the order its process first met them, so "Pressure is
blue" differed between benches and between restarts. Now the project's own file
``source_colors.json`` (key -> #rrggbb, beside source_names.json) holds them: the
colour a channel has when a dashboard first shows it is written there, the channel
settings dialog changes it, every display follows, and the file travels with the
folder (the git sync keeps ours on a conflict, as for the names). 1.4.2 benches
ignore the file and never drop it; a hub record never writes it."""

import json
import os
import subprocess
import tempfile

import pytest


@pytest.fixture
def colour_state():
    """color_for's process-wide maps, restored after the test."""
    from ferrodac.ui import _common
    saved = dict(_common._COLOR_MAP), dict(_common._PROJECT_COLORS)
    _common._COLOR_MAP.clear()
    _common._PROJECT_COLORS.clear()
    yield _common
    _common._COLOR_MAP.clear()
    _common._COLOR_MAP.update(saved[0])
    _common._PROJECT_COLORS.clear()
    _common._PROJECT_COLORS.update(saved[1])


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


def _file(folder) -> dict:
    with open(os.path.join(str(folder), "source_colors.json"), encoding="utf-8") as fh:
        return json.load(fh)


# -- the file ------------------------------------------------------------------
def test_the_colours_file_round_trip_keeps_what_this_version_does_not_know(tmp_path):
    from ferrodac.core import channelcolors as cc
    assert cc.read(str(tmp_path)).colors == {} and cc.read(str(tmp_path)).writable
    assert not (tmp_path / "source_colors.json").exists()      # a read creates nothing
    later = {"version": 2, "colors": {"dev/x": {"color": "#010203", "width": 2},
                                      "dev/y": "blue", "dev/z": "#ABC"},
             "styles": {"dev/x": "dashed"}}
    (tmp_path / "source_colors.json").write_text(json.dumps(later), encoding="utf-8")
    assert cc.read(str(tmp_path)).colors == {"dev/z": "#aabbcc"}   # only what it can draw
    done = cc.write(str(tmp_path), {"dev/a": "#FF0000", "dev/z": "#00ff00"})
    assert done is not None and done.colors == {"dev/a": "#ff0000", "dev/z": "#00ff00"}
    doc = _file(tmp_path)
    assert doc["version"] == 2 and doc["styles"] == {"dev/x": "dashed"}   # kept
    assert doc["colors"]["dev/x"] == {"color": "#010203", "width": 2}     # kept
    assert doc["colors"]["dev/y"] == "blue"                              # kept
    # an automatic colour never replaces one the file holds
    done = cc.write(str(tmp_path), {"dev/a": "#123456", "dev/b": "#654321"},
                    keep_existing=True)
    assert done is not None
    assert done.colors == {"dev/a": "#ff0000", "dev/b": "#654321", "dev/z": "#00ff00"}
    assert not (tmp_path / "source_colors.json.tmp").exists()
    assert cc.normalize(" #AbC ") == "#aabbcc" and cc.normalize("red") == ""
    assert cc.normalize(None) == "" and cc.normalize("#12345") == ""


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"colors": ["#ff0000"]}',
                                  "\udcff"])
def test_an_unreadable_colours_file_is_never_rewritten(tmp_path, text):
    from ferrodac.core import channelcolors as cc
    path = tmp_path / "source_colors.json"
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    before = path.read_bytes()
    got = cc.read(str(tmp_path))
    assert got.colors == {} and not got.writable
    assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}) is None
    assert path.read_bytes() == before


def test_a_refused_write_returns_none_and_is_reported_once(tmp_path, caplog):
    from ferrodac.core import channelcolors as cc
    (tmp_path / "source_colors.json.tmp").mkdir()       # the folder refuses the write
    with caplog.at_level("WARNING", logger="ferrodac"):
        assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}) is None
        assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}) is None
    assert len([r for r in caplog.records if "could not save" in r.getMessage()]) == 1
    assert not (tmp_path / "source_colors.json").exists()
    (tmp_path / "source_colors.json.tmp").rmdir()
    assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}).colors == {"dev/a": "#ff0000"}


def test_a_hub_record_never_writes_the_colours_file(tmp_path):
    """Its own file, not part of the record: neither a record nor its re-send
    (the hub's echo) touches it."""
    from ferrodac.core.projects import ProjectManager
    mgr = ProjectManager(str(tmp_path / "projects.json"),
                         hub_cache_dir=str(tmp_path / "hub_cache"))
    rec = {"id": "h1", "name": "Shared", "version": 2, "deleted": False,
           "sources": ["dev/a"], "windows": [], "git_remote": "",
           "layouts": {"Main": '{"layout": {"panels": []}}\n'}}
    hp = mgr.apply_hub_record(dict(rec))
    blob = '{\n  "colors": {\n    "dev/a": "#ff0000"\n  }\n}\n'
    (tmp_path / "hub_cache" / "h1" / "source_colors.json").write_text(blob)
    assert hp is not None and os.path.samefile(hp.path, tmp_path / "hub_cache" / "h1")
    mgr.apply_hub_record(dict(rec, version=3, name="Shared 2",
                              layouts={"Main": '{"layout": {"panels": [{"id": "p"}]}}\n'}))
    mgr.apply_hub_record(dict(rec, version=3, name="Shared 2"), force=True)
    assert (tmp_path / "hub_cache" / "h1" / "source_colors.json").read_text() == blob


# -- the git sync ----------------------------------------------------------------
def _bare(tmp_path):
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _origin_file(bare, rel):
    return subprocess.run(["git", "-C", str(bare), "show", f"main:{rel}"],
                          capture_output=True, text=True, check=True).stdout


def test_the_sync_keeps_our_colours_on_a_conflict_and_projectgit_is_unchanged():
    from ferrodac.core.projectgit import keep_ours
    from ferrodac.ui.projectsync import sync_keep_ours
    assert sync_keep_ours("source_colors.json") and sync_keep_ours("./source_colors.json")
    assert sync_keep_ours(".\\source_colors.json")
    assert not sync_keep_ours("docs/source_colors.json") and not sync_keep_ours("x.json")
    for rel in ("source_names.json", "project.json", "layouts/Main.json",
                "reports/r.csv", "docs/a.md"):
        assert sync_keep_ours(rel) == keep_ours(rel)            # the rest as before
    assert not keep_ours("source_colors.json")    # 1.4.2's policy (the hub's import) as is


def test_a_142_bench_syncing_beside_it_never_drops_the_colours(tmp_path, git_isolated):
    """A 1.4.3 bench (A) fixes colours and publishes them; a 1.4.2 bench (B, the
    default policy, which knows no colours file) pulls, renames a channel, edits a
    layout and publishes, concurrently with A changing a colour: the colours file
    reaches B untouched and origin keeps A's latest, byte for byte."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import sync_keep_ours
    bare = _bare(tmp_path)
    a = tmp_path / "a"
    a.mkdir()
    (a / "project.json").write_text('{"name": "P"}\n')
    (a / "layouts").mkdir()
    (a / "layouts" / "Main.json").write_text('{"layout": {"panels": []}}\n')
    ra = ProjectRepo(str(a))
    assert ra.commit("init")
    ra.set_remote(str(bare))
    assert cc.write(str(a), {"dev/p": "#4fc3f7", "dev/t": "#ff8a65"}) is not None
    assert ra.sync(keep_ours=sync_keep_ours).ok
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    published = _origin_file(bare, "source_colors.json")
    assert (b / "source_colors.json").read_text() == published
    # concurrently: A recolours, B (1.4.2) renames and edits the layout
    assert cc.write(str(a), {"dev/p": "#e57373"}) is not None
    assert ra.sync(keep_ours=sync_keep_ours).ok
    (b / "source_names.json").write_text('{"names": {"dev/p": "Chamber"}}\n')
    (b / "layouts" / "Main.json").write_text('{"layout": {"panels": [{"id": "c"}]}}\n')
    res = rb.sync()                                          # 1.4.2: the default policy
    assert res.ok and res.pushed, res
    assert "source_colors.json" in res.pulled
    latest = _origin_file(bare, "source_colors.json")
    assert json.loads(latest)["colors"] == {"dev/p": "#e57373", "dev/t": "#ff8a65"}
    assert (b / "source_colors.json").read_text() == latest
    assert _origin_file(bare, "source_names.json") == '{"names": {"dev/p": "Chamber"}}\n'
    assert ra.sync(keep_ours=sync_keep_ours).ok              # and A gets B's work
    assert (a / "source_colors.json").read_text() == latest
    assert (a / "source_names.json").exists()


def test_two_benches_colouring_at_once_never_block_the_sync(tmp_path, git_isolated):
    """Two 1.4.3 benches give colours at the same time: the one that merges last
    keeps its copy and publishes it, the other takes it at its next sync (as for
    the channel names). 1.4.2's policy would stop the sync on that file."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import sync_keep_ours
    bare = _bare(tmp_path)
    a = tmp_path / "a"
    a.mkdir()
    (a / "project.json").write_text("{}\n")
    ra = ProjectRepo(str(a))
    assert ra.commit("init")
    ra.set_remote(str(bare))
    assert cc.write(str(a), {"dev/p": "#4fc3f7"}) is not None
    assert ra.sync(keep_ours=sync_keep_ours).ok
    b = tmp_path / "b"
    ProjectRepo.clone(str(bare), str(b), allow_local=True)
    rb = ProjectRepo(str(b))
    assert cc.write(str(a), {"dev/p": "#81c784"}) is not None
    assert ra.sync(keep_ours=sync_keep_ours).ok
    assert cc.write(str(b), {"dev/p": "#ba68c8"}) is not None
    assert not rb.sync().ok and not rb.in_conflict()         # 1.4.2's policy: stopped
    res = rb.sync(keep_ours=sync_keep_ours)
    assert res.ok and res.pushed, res
    assert "source_colors.json" in res.message
    assert json.loads(_origin_file(bare, "source_colors.json"))["colors"] == {
        "dev/p": "#ba68c8"}
    assert ra.sync(keep_ours=sync_keep_ours).ok
    assert cc.read(str(a)).colors == {"dev/p": "#ba68c8"}    # one colour everywhere


# -- color_for -------------------------------------------------------------------
def test_color_for_takes_the_projects_colour_and_else_the_least_used(colour_state):
    from ferrodac.ui._common import CHANNEL_COLORS, color_for, set_project_colors
    first = [color_for(f"k{i}") for i in range(12)]
    assert first == [CHANNEL_COLORS[i % 10] for i in range(12)]   # 1.4.2's round robin
    assert set_project_colors({"k0": "#123456"}) == ["k0"]
    assert color_for("k0") == "#123456"
    # a project's colours count as used: a new channel avoids them
    colour_state._COLOR_MAP.clear()
    set_project_colors({"a": CHANNEL_COLORS[0], "b": CHANNEL_COLORS[1]})
    assert color_for("c") == CHANNEL_COLORS[2]
    assert color_for("a") == CHANNEL_COLORS[0]
    # a key that loses its project colour goes back to the one this process gave it
    color_for("d")
    set_project_colors({"a": CHANNEL_COLORS[0], "b": CHANNEL_COLORS[1],
                        "d": "#00ff00"})
    assert set_project_colors({"a": CHANNEL_COLORS[0], "b": CHANNEL_COLORS[1]}) == ["d"]
    assert color_for("d") == CHANNEL_COLORS[3]


# -- the dashboard ---------------------------------------------------------------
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


def _pen(curve) -> str:
    return curve.opts["pen"].color().name()


@pytest.mark.ui
def test_a_new_colour_repaints_curves_readouts_and_cards_in_place(qapp, colour_state):
    from ferrodac.ui._common import color_for
    from ferrodac.ui.docks import SourcesPanel
    from ferrodac.ui.workspace import SourcePort
    db, area, manager = _dash()
    try:
        for k, n in (("dev/a", "A"), ("dev/b", "B")):
            db._sources[k] = SourcePort(k, n, "float", "K", "Dev", "device")
        chart, numeric = db.add_panel("chart"), db.add_panel("numeric")
        for k in ("dev/a", "dev/b"):
            db.set_route(k, chart, True)
        db.set_route("dev/a", numeric, True)
        cp, npanel = db.panel(chart), db.panel(numeric)
        curve = cp._curves["dev/a"]
        legend = [label.text for _s, label in cp._legend.items]
        assert _pen(curve) == color_for("dev/a")
        assert db.display_source_keys() == ["dev/a", "dev/b"]
        removed = []
        orig = cp.remove_source
        cp.remove_source = lambda key: (removed.append(key), orig(key))[1]
        db.set_channel_colors({"dev/a": "#123456"})
        assert db.channel_colors() == {"dev/a": "#123456"}
        assert cp._curves["dev/a"] is curve and _pen(curve) == "#123456"   # in place
        assert removed == []                                  # no re-route, no backfill
        assert [label.text for _s, label in cp._legend.items] == legend
        ro = npanel._readouts["dev/a"]
        assert ro.lcd.palette().color(ro.lcd.foregroundRole()).name() == "#123456"
        assert "#123456" in ro._name.styleSheet()
        assert db.routed("dev/a") == {chart, numeric}
        sp = SourcesPanel(manager, db)
        qapp.processEvents()
        assert "#123456" in sp._cards["dev/a"].value_label.styleSheet()
        db.set_channel_colors({"dev/a": "#123456", "dev/b": "#654321"})   # one more
        assert _pen(cp._curves["dev/b"]) == "#654321" and _pen(curve) == "#123456"
        db.set_channel_colors({})                             # another project
        assert _pen(curve) == color_for("dev/a") != "#123456"
        sp.deleteLater()
    finally:
        area.close()


@pytest.mark.ui
def test_the_channel_settings_dialog_picks_a_colour(qapp, colour_state, monkeypatch):
    from qtpy.QtGui import QColor
    from qtpy.QtWidgets import QColorDialog
    from ferrodac.ui.docks import SourceSettingsDialog
    from ferrodac.ui.workspace import SourcePort
    port = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
    dlg = SourceSettingsDialog(port, color="#4FC3F7")
    assert dlg.color() == ""                                  # untouched: no change
    assert dlg._pick.text() == "Sky blue" and dlg._pick.toolTip()
    menu = dlg._pick.menu()
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts[0] == "Sky blue" and texts[-1] == "Other colour…" and len(texts) == 11
    assert all(a.toolTip() for a in menu.actions() if not a.isSeparator())
    next(a for a in menu.actions() if a.text() == "Red").trigger()
    assert dlg.color() == "#e57373" and dlg._pick.text() == "Red"
    monkeypatch.setattr(QColorDialog, "getColor",
                        staticmethod(lambda *a, **k: QColor("#102030")))
    menu.actions()[-1].trigger()                              # Other colour…
    assert dlg.color() == "#102030" and dlg._pick.text() == "#102030"
    dlg.set_color("#4fc3f7")
    assert dlg.color() == ""                                  # back to what it had
    dlg.deleteLater()


# -- the window ------------------------------------------------------------------
def _route_chart(w, key="u1/a"):
    w.dashboard.add_remote_device("u1", "Remote", [("a", "A", "float", "K"),
                                                   ("b", "B", "float", "K")])
    pid = w.dashboard.add_panel("chart")
    w.dashboard.set_route(key, pid, True)
    return w.dashboard.panel(pid)


@pytest.mark.ui
def test_a_shown_channel_gets_its_colour_fixed_in_the_project(qapp, make_window,
                                                              colour_state):
    """A solo project: the colour a channel has when a chart first shows it goes
    into source_colors.json (nothing changes on screen), survives a restart of the
    colours, and a colleague's file arriving with the sync recolours the curve."""
    w = make_window()
    try:
        mgr = w._project_mgr
        p = mgr.track(tempfile.mkdtemp(), "Experiment 1")
        w._switch_project(p.id)
        chart = _route_chart(w)
        shown = _pen(chart._curves["u1/a"])
        qapp.processEvents()
        assert w._colour_pin_timer.isActive()                 # the routes changed
        w._pin_channel_colours()
        assert _file(p.path) == {"colors": {"u1/a": shown}}   # only what a chart shows
        assert _pen(chart._curves["u1/a"]) == shown           # nothing changed on screen
        colour_state._COLOR_MAP.clear()                       # a restart: first-meet order
        colour_state._PROJECT_COLORS.clear()                  # is gone, the file is not
        w._apply_source_colours()
        assert w.dashboard.channel_colors() == {"u1/a": shown}
        with open(os.path.join(p.path, "source_colors.json"), "w") as fh:
            json.dump({"colors": {"u1/a": "#102030"}}, fh)    # a colleague's, pulled
        w._on_project_synced(p.id, ["source_colors.json"])
        assert _pen(chart._curves["u1/a"]) == "#102030"
        w._pin_channel_colours()                              # nothing new: left alone
        assert _file(p.path) == {"colors": {"u1/a": "#102030"}}
        did = next(pp.id for pp in mgr.projects() if pp.name == "Default")
        w._switch_project(did)                                # another project
        assert w.dashboard.channel_colors() == {}
    finally:
        w.close()


@pytest.mark.ui
def test_no_colour_is_written_unasked_before_a_hub_projects_sync(qapp, make_window,
                                                                 colour_state,
                                                                 monkeypatch):
    """A hub project waits for its first good sync of the session (a bench that
    wrote first would put its colours over its colleagues'); a folder with a git
    remote of its own never gets the file unasked."""
    w = make_window()
    try:
        mgr = w._project_mgr
        p = mgr.track(tempfile.mkdtemp(), "Shared")
        w._switch_project(p.id)
        _route_chart(w)
        sync = w._project_sync
        state = {"synced": False}
        monkeypatch.setattr(mgr, "is_on_hub", lambda pid: pid == p.id)
        monkeypatch.setattr(sync, "remote_for", lambda pid: "https://hub/p.git")
        monkeypatch.setattr(sync, "synced_this_session", lambda pid: state["synced"])
        monkeypatch.setattr(sync, "in_flight", lambda pid: False)
        touched = []
        monkeypatch.setattr(sync, "touch", lambda pid, why="": touched.append(why))
        w._pin_channel_colours()
        assert not os.path.exists(os.path.join(p.path, "source_colors.json"))
        state["synced"] = True
        w._pin_channel_colours()
        assert set(_file(p.path)["colors"]) == {"u1/a"} and touched == ["channel colours"]

        q = mgr.track(tempfile.mkdtemp(), "Own clone")
        subprocess.run(["git", "init", "-q", q.path], check=True)
        subprocess.run(["git", "-C", q.path, "remote", "add", "origin",
                        "https://example.invalid/x.git"], check=True)
        w._switch_project(q.id)
        _route_chart(w, "u1/b")
        w._pin_channel_colours()
        assert not os.path.exists(os.path.join(q.path, "source_colors.json"))
    finally:
        w.close()


@pytest.mark.ui
def test_the_channel_settings_store_a_chosen_colour(qapp, make_window, colour_state,
                                                    monkeypatch):
    import ferrodac.ui.docks as docks
    w = make_window()
    try:
        mgr = w._project_mgr
        p = mgr.track(tempfile.mkdtemp(), "Experiment 1")
        w._switch_project(p.id)
        chart = _route_chart(w)

        class Dlg:                                     # the ⚙ dialog answers "Red"
            def __init__(self, port, parent=None):
                assert port.key == "u1/a"
            def exec(self):
                return 1
            def name(self):
                return ""
            def color(self):
                return "#e57373"
        monkeypatch.setattr(docks, "SourceSettingsDialog", Dlg)
        w._open_source_settings("u1/a")
        assert _file(p.path) == {"colors": {"u1/a": "#e57373"}}
        assert _pen(chart._curves["u1/a"]) == "#e57373"
        assert not os.path.exists(os.path.join(p.path, "source_names.json"))
        tmp = os.path.join(p.path, "source_colors.json")
        with open(tmp, "w") as fh:
            fh.write("{broken")                        # unreadable: refused, kept
        Dlg.color = lambda self: "#102030"
        w._open_source_settings("u1/a")
        with open(tmp) as fh:
            assert fh.read() == "{broken"
        assert "not saved" in w.statusBar().currentMessage()
        assert _pen(chart._curves["u1/a"]) == "#e57373"
    finally:
        w.close()
