"""Channel colours fixed per project (DESIGN §8.5.13 Q-A5, §8.2): up to 1.4.2 every
bench coloured channels in the order its process first met them, so "Pressure is
blue" differed between benches and between restarts. Now the project's own file
``source_colors.json`` (key -> #rrggbb, beside source_names.json) holds them: the
colour a channel has when a dashboard first shows it is written there, the channel
settings dialog changes it, every display follows, and the file travels with the
folder (a git conflict on it is merged key by key). 1.4.2 benches ignore the file
and never drop it; a hub record never writes it."""

import json
import os
import subprocess
import time
import types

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
    # a later version's entry is never replaced, not even by a colour a user picks:
    # its other fields would be lost for everyone
    done = cc.write(str(tmp_path), {"dev/x": "#e57373", "dev/y": "#e57373"})
    assert done is not None and not done.wrote
    assert "dev/x" not in done.colors and "dev/y" not in done.colors
    assert _file(tmp_path)["colors"]["dev/x"] == {"color": "#010203", "width": 2}
    assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}).wrote is False   # unchanged
    assert cc.write(str(tmp_path), {"dev/a": "#00ff00"}).wrote is True


def test_the_colours_file_has_the_same_bytes_on_every_system(tmp_path, monkeypatch):
    """Written with LF line ends on every system (a Windows bench wrote CRLF): a
    Windows and a Linux bench then change only the lines they mean to, and git
    merges them."""
    from ferrodac.core import channelcolors as cc
    seen, put = [], cc.put_file
    monkeypatch.setattr(cc, "put_file", lambda path, raw: seen.append(raw) or put(path, raw))
    monkeypatch.setattr(os, "linesep", "\r\n")          # (a Windows bench)
    assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}).wrote
    assert (tmp_path / "source_colors.json").read_bytes() == seen[0]    # bytes, not text
    assert b"\r" not in seen[0]


def test_merge3_takes_each_key_from_the_side_that_changed_it():
    from ferrodac.core.channelcolors import merge3
    base = {"a": "#111111", "b": "#222222", "c": "#333333", "gone": "#444444"}
    ours = {"a": "#aaaaaa", "b": "#222222", "c": "#333333", "gone": "#444444",
            "new": "#555555", "both": "#666666"}
    theirs = {"a": "#111111", "b": "#bbbbbb", "c": {"color": "#cccccc", "width": 2},
              "both": "#777777", "theirs": "#888888"}
    assert merge3(base, ours, theirs) == {
        "a": "#aaaaaa",                       # ours changed it
        "b": "#bbbbbb",                       # theirs changed it
        "c": {"color": "#cccccc", "width": 2},   # a later version's entry, as stored
        "new": "#555555", "theirs": "#888888",   # each side's additions
        "both": "#666666"}                    # both added it differently: ours
    # "gone": theirs removed it and ours left it as it was
    assert merge3({}, {"a": "#aaaaaa"}, {"b": "#bbbbbb"}) == {"a": "#aaaaaa",
                                                              "b": "#bbbbbb"}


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


def test_a_refused_write_returns_none_and_is_reported_once(tmp_path, caplog, monkeypatch):
    from ferrodac.core import channelcolors as cc

    def refused(path, raw):
        raise PermissionError(13, "refused", path)
    monkeypatch.setattr(cc, "put_file", refused)
    with caplog.at_level("WARNING", logger="ferrodac"):
        assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}) is None
        assert cc.write(str(tmp_path), {"dev/a": "#ff0000"}) is None
    assert len([r for r in caplog.records if "could not save" in r.getMessage()]) == 1
    assert not (tmp_path / "source_colors.json").exists()
    monkeypatch.undo()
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


def _seed(tmp_path, colors, layout=False):
    """Bench A with a first commit and ``colors`` published to a bare origin."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.projectsync import sync_project
    bare = _bare(tmp_path)
    a = tmp_path / "a"
    a.mkdir()
    (a / "project.json").write_text('{"name": "P"}\n')
    if layout:
        (a / "layouts").mkdir()
        (a / "layouts" / "Main.json").write_text('{"layout": {"panels": []}}\n')
    ra = ProjectRepo(str(a))
    assert ra.commit("init")
    ra.set_remote(str(bare))
    assert cc.write(str(a), colors) is not None
    assert sync_project(ra).ok
    return bare, a, ra


def _clone(bare, folder):
    from ferrodac.core.projectgit import ProjectRepo
    ProjectRepo.clone(str(bare), str(folder), allow_local=True)
    return ProjectRepo(str(folder))


def test_a_142_bench_syncing_beside_it_never_drops_the_colours(tmp_path, git_isolated):
    """A 1.4.3 bench (A) fixes colours and publishes them; a 1.4.2 bench (B, the
    default policy, which knows no colours file) pulls, renames a channel, edits a
    layout and publishes, concurrently with A changing a colour: the colours file
    reaches B untouched and origin keeps A's latest, byte for byte."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.ui.projectsync import sync_project
    bare, a, ra = _seed(tmp_path, {"dev/p": "#4fc3f7", "dev/t": "#ff8a65"}, layout=True)
    b = tmp_path / "b"
    rb = _clone(bare, b)
    published = _origin_file(bare, "source_colors.json")
    assert (b / "source_colors.json").read_text() == published
    # concurrently: A recolours, B (1.4.2) renames and edits the layout
    assert cc.write(str(a), {"dev/p": "#e57373"}) is not None
    assert sync_project(ra).ok
    (b / "source_names.json").write_text('{"names": {"dev/p": "Chamber"}}\n')
    (b / "layouts" / "Main.json").write_text('{"layout": {"panels": [{"id": "c"}]}}\n')
    res = rb.sync()                                          # 1.4.2: the default policy
    assert res.ok and res.pushed, res
    assert "source_colors.json" in res.pulled
    latest = _origin_file(bare, "source_colors.json")
    assert json.loads(latest)["colors"] == {"dev/p": "#e57373", "dev/t": "#ff8a65"}
    assert (b / "source_colors.json").read_text() == latest
    assert _origin_file(bare, "source_names.json") == '{"names": {"dev/p": "Chamber"}}\n'
    assert sync_project(ra).ok                               # and A gets B's work
    assert (a / "source_colors.json").read_text() == latest
    assert (a / "source_names.json").exists()


def test_two_benches_colouring_the_same_channel_never_block_the_sync(tmp_path,
                                                                    git_isolated):
    """Two 1.4.3 benches give one channel a colour at the same time: the one that
    merges last keeps its colour and publishes it, the other takes it at its next
    sync (as for the channel names). 1.4.2's policy would stop the sync there."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.ui.projectsync import sync_project
    bare, a, ra = _seed(tmp_path, {"dev/p": "#4fc3f7"})
    b = tmp_path / "b"
    rb = _clone(bare, b)
    assert cc.write(str(a), {"dev/p": "#81c784"}) is not None
    assert sync_project(ra).ok
    assert cc.write(str(b), {"dev/p": "#ba68c8"}) is not None
    assert not rb.sync().ok and not rb.in_conflict()         # 1.4.2's policy: stopped
    res = sync_project(rb)
    assert res.ok and res.pushed, res
    assert "source_colors.json" in res.message
    assert json.loads(_origin_file(bare, "source_colors.json"))["colors"] == {
        "dev/p": "#ba68c8"}
    assert sync_project(ra).ok
    assert cc.read(str(a)).colors == {"dev/p": "#ba68c8"}    # one colour everywhere


def test_a_hand_picked_colour_survives_a_colleagues_automatic_one(tmp_path,
                                                                  git_isolated):
    """On A the user picks Red for p2; meanwhile a chart on B first shows p4 and B
    fixes its colour. Both edit the file, git conflicts on it (adjacent lines), and
    keeping B's whole copy would put p2 back to orange on every bench. The sync
    merges the file key by key instead: p2 red and p4 everywhere."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.ui.projectsync import sync_project
    bare, a, ra = _seed(tmp_path, {"tpg/p1": "#4fc3f7", "tpg/p2": "#ff8a65",
                                   "tpg/p3": "#81c784"})
    b = tmp_path / "b"
    rb = _clone(bare, b)
    assert cc.write(str(a), {"tpg/p2": "#e57373"}).wrote             # picked by hand
    assert cc.write(str(b), {"tpg/p4": "#ba68c8"}, keep_existing=True).wrote   # fixed
    assert sync_project(ra).ok
    res = sync_project(rb)
    assert res.ok and res.pushed, res
    assert res.message == "Merged (merged the channel colours key by key). Pushed."
    assert "source_colors.json" in res.pulled                # p2 changed here
    want = {"tpg/p1": "#4fc3f7", "tpg/p2": "#e57373", "tpg/p3": "#81c784",
            "tpg/p4": "#ba68c8"}
    assert json.loads(_origin_file(bare, "source_colors.json"))["colors"] == want
    assert cc.read(str(b)).colors == want and not rb.is_dirty()
    assert sync_project(ra).ok
    assert cc.read(str(a)).colors == want


def test_a_colours_conflict_that_cannot_be_read_keeps_ours_and_never_blocks(
        tmp_path, git_isolated, monkeypatch, caplog):
    """The merge note runs inside git's merge: if it fails, the sync keeps this
    bench's copy as before and never leaves the folder mid-merge."""
    from ferrodac.core import channelcolors as cc
    from ferrodac.ui import projectsync
    bare, a, ra = _seed(tmp_path, {"dev/p": "#4fc3f7", "dev/q": "#ff8a65"})
    b = tmp_path / "b"
    rb = _clone(bare, b)
    assert cc.write(str(a), {"dev/p": "#81c784"}).wrote
    assert projectsync.sync_project(ra).ok
    assert cc.write(str(b), {"dev/q": "#ba68c8"}).wrote

    def broken(self, rel):
        raise OSError("disk gone")
    monkeypatch.setattr(projectsync.ColourConflicts, "_sides", broken)
    with caplog.at_level("WARNING", logger="ferrodac.projectsync"):
        res = projectsync.sync_project(rb)
    assert res.ok and not rb.in_conflict(), res
    assert "kept this copy of source_colors.json" in res.message
    assert any("disk gone" in r.getMessage() for r in caplog.records)


def test_noted_conflicts_fold_in_merge_order():
    """A push origin rejected is merged again: the second conflict is merged on top
    of the first one's result, and later clean merges on top of that."""
    from ferrodac.ui.projectsync import ColourConflicts
    noted = ColourConflicts("unused")
    b1, o1 = {"k": "#111111", "m": "#111111"}, {"k": "#111111", "m": "#aaaaaa"}
    t1 = {"k": "#222222", "m": "#111111"}                 # theirs changed k
    t2 = {"k": "#333333", "m": "#111111", "n": "#444444"}  # …again, and added n
    noted.seen = [(b1, o1, t1), (t1, o1, t2)]
    assert noted.merged(dict(o1)) == {"k": "#333333", "m": "#aaaaaa", "n": "#444444"}
    noted.seen = [(b1, o1, t1)]
    later = dict(o1, z="#999999")                         # a clean merge after it
    assert noted.merged(later) == {"k": "#222222", "m": "#aaaaaa", "z": "#999999"}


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


def test_a_colleagues_colour_moves_a_channel_off_it(colour_state):
    """This bench met x and y first; the project's file then gives z the colour y
    shows. y gets a free colour (and is recoloured), so no two channels share one
    while the palette has a free one; once the palette is used up nothing moves."""
    from ferrodac.ui._common import CHANNEL_COLORS, color_for, set_project_colors
    assert (color_for("x"), color_for("y")) == (CHANNEL_COLORS[0], CHANNEL_COLORS[1])
    changed = set_project_colors({"z": CHANNEL_COLORS[1]})
    assert color_for("z") == CHANNEL_COLORS[1] and "y" in changed and "x" not in changed
    assert color_for("y") not in (CHANNEL_COLORS[0], CHANNEL_COLORS[1])
    assert set_project_colors({"z": CHANNEL_COLORS[1]}) == []      # the same again
    full = {f"p{i}": c for i, c in enumerate(CHANNEL_COLORS)}
    set_project_colors(full)
    shown = color_for("x"), color_for("y")
    assert set_project_colors(full) == [] and (color_for("x"), color_for("y")) == shown


def test_the_colours_to_fix_never_repeat_one_while_the_palette_has_a_free_one(
        colour_state):
    """Twelve channels met (the Sources panel lists them): k0 and k10 share sky blue
    on screen, as in 1.4.2. Fixing both would make that for good, on every bench:
    the later one gets a free colour instead."""
    from ferrodac.ui._common import (CHANNEL_COLORS, color_for, colors_to_fix,
                                     set_project_colors)
    for i in range(12):
        color_for(f"k{i}")
    assert color_for("k0") == color_for("k10") == CHANNEL_COLORS[0]
    got = colors_to_fix(["k0", "k10", "k1"])
    assert got["k0"] == CHANNEL_COLORS[0] and got["k1"] == CHANNEL_COLORS[1]
    assert got["k10"] not in (CHANNEL_COLORS[0], CHANNEL_COLORS[1])
    assert color_for("k10") == CHANNEL_COLORS[0]               # changes nothing itself
    set_project_colors({"k1": CHANNEL_COLORS[1]})
    assert "k1" not in colors_to_fix(["k1", "k2"])             # has one already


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
        sp = SourcesPanel(manager, db)                        # its cards exist already
        qapp.processEvents()
        assert color_for("dev/a") in sp._cards["dev/a"].value_label.styleSheet()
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
        qapp.processEvents()
        assert "#123456" in sp._cards["dev/a"].value_label.styleSheet()   # follows
        db.set_channel_colors({"dev/a": "#123456", "dev/b": "#654321"})   # one more
        assert _pen(cp._curves["dev/b"]) == "#654321" and _pen(curve) == "#123456"
        db.set_channel_colors({})                             # another project
        assert _pen(curve) == color_for("dev/a") != "#123456"
        sp.deleteLater()
    finally:
        area.close()


@pytest.mark.ui
def test_spectra_recolour_in_place_and_a_plugin_widget_re_adds(qapp, colour_state):
    from ferrodac.plugin import Widget, register_widget
    from ferrodac.ui.widget import WIDGET_TYPES
    from ferrodac.ui.workspace import SourcePort

    calls = []

    @register_widget("Colour probe")
    class Probe(Widget):                       # a third party's: no recolor_source
        kind = "test_colour_probe"
        accepts = frozenset({"float"})

        def add_source(self, key, source):
            calls.append(("add", key))

        def remove_source(self, key):
            calls.append(("remove", key))

    db, area, _manager = _dash()
    try:
        db._sources["dev/s"] = SourcePort("dev/s", "S", "trace", "", "Dev", "device")
        db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
        spec, wf, probe = (db.add_panel(k) for k in ("spectrum", "specwf",
                                                     "test_colour_probe"))
        for pid in (spec, wf):
            db.set_route("dev/s", pid, True)
        db.set_route("dev/a", probe, True)
        curves = [db.panel(pid)._curves["dev/s"] for pid in (spec, wf)]
        calls.clear()
        db.set_channel_colors({"dev/s": "#123456", "dev/a": "#654321"})
        assert [db.panel(pid)._curves["dev/s"] for pid in (spec, wf)] == curves
        assert [_pen(c) for c in curves] == ["#123456", "#123456"]
        assert calls == [("remove", "dev/a"), ("add", "dev/a")]   # drop + re-add
    finally:
        WIDGET_TYPES.pop("test_colour_probe", None)
        area.close()


@pytest.mark.ui
def test_the_channel_settings_dialog_picks_a_colour(qapp, colour_state, monkeypatch):
    from qtpy.QtGui import QColor
    from qtpy.QtWidgets import QColorDialog
    from ferrodac.ui.docks import SourceSettingsDialog
    from ferrodac.ui.workspace import SourcePort
    port = SourcePort("dev/a", "A", "float", "K", "Dev", "device")
    dlg = SourceSettingsDialog(port, color="#4FC3F7", stored="#4FC3F7")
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
    assert dlg.color() == ""                                  # the project's already
    dlg.deleteLater()
    # the project has no colour for it yet (a clone kept in step by hand, where the
    # app fixes none itself): picking the colour it shows stores that colour
    dlg = SourceSettingsDialog(port, color="#4FC3F7")
    assert dlg.color() == ""                                  # untouched: nothing
    next(a for a in dlg._pick.menu().actions() if a.text() == "Sky blue").trigger()
    assert dlg.color() == "#4fc3f7"
    dlg.deleteLater()


# -- the window ------------------------------------------------------------------
def _route_chart(w, key="u1/a", channels=("a", "b")):
    w.dashboard.add_remote_device("u1", "Remote", [(c, c.upper(), "float", "K")
                                                   for c in channels])
    pid = w.dashboard.add_panel("chart")
    for k in (key,) if isinstance(key, str) else key:
        w.dashboard.set_route(k, pid, True)
    return w.dashboard.panel(pid)


def _solo(w, tmp_path, name="Experiment 1"):
    folder = tmp_path / name.replace(" ", "_")
    folder.mkdir()
    p = w._project_mgr.track(str(folder), name)
    w._switch_project(p.id)
    w._colour_pin_timer.stop()                 # the test fixes colours itself
    return p


_HUB_REC = {"id": "h1", "name": "Shared", "version": 2, "deleted": False,
            "sources": [], "windows": [], "git_remote": "https://hub/h1.git",
            "layouts": {"Main": '{"layout": {"panels": []}}\n'}}


class _SyncSpy:
    """The project sync's answers and calls, for ``_may_pin_colours``."""

    def __init__(self, w, monkeypatch, eligible=True, synced=True, flight=False):
        from ferrodac.ui.projectsync import Eligibility
        self.state = {"eligible": eligible, "synced": synced, "flight": flight}
        self.synced, self.touched = [], []
        sync = w._project_sync
        monkeypatch.setattr(sync, "eligible", lambda pid: Eligibility(
            self.state["eligible"], "" if self.state["eligible"] else "not connected"))
        monkeypatch.setattr(sync, "synced_this_session",
                            lambda pid: self.state["synced"])
        monkeypatch.setattr(sync, "in_flight", lambda pid: self.state["flight"])
        monkeypatch.setattr(sync, "sync",
                            lambda pid, why="": self.synced.append(why) or True)
        monkeypatch.setattr(sync, "touch",
                            lambda pid, why="": self.touched.append(why) or True)


@pytest.mark.ui
def test_a_shown_channel_gets_its_colour_fixed_in_the_project(qapp, make_window,
                                                              colour_state, tmp_path):
    """A solo project: the colour a channel has when a chart first shows it goes
    into source_colors.json (nothing changes on screen), survives a restart of the
    colours, and a colleague's file arriving with the sync recolours the curve."""
    w = make_window()
    mgr = w._project_mgr
    p = _solo(w, tmp_path)
    chart = _route_chart(w)
    w.dashboard.set_route("gone/x", chart.panel_id, True)     # kept as intent
    shown = _pen(chart._curves["u1/a"])
    qapp.processEvents()
    assert w._colour_pin_timer.isActive()                     # the routes changed
    w._pin_channel_colours()
    # only what a chart shows; not a route kept for a source this bench lacks
    assert _file(p.path) == {"colors": {"u1/a": shown}}
    assert _pen(chart._curves["u1/a"]) == shown               # nothing changed on screen
    colour_state._COLOR_MAP.clear()                           # a restart: first-meet order
    colour_state._PROJECT_COLORS.clear()                      # is gone, the file is not
    w._apply_source_colours()
    assert w.dashboard.channel_colors() == {"u1/a": shown}
    with open(os.path.join(p.path, "source_colors.json"), "w") as fh:
        json.dump({"colors": {"u1/a": "#102030"}}, fh)        # a colleague's, pulled
    w._on_project_synced(p.id, ["source_colors.json"])
    assert _pen(chart._curves["u1/a"]) == "#102030"
    w._pin_channel_colours()                                  # nothing new: left alone
    assert _file(p.path) == {"colors": {"u1/a": "#102030"}}
    did = next(pp.id for pp in mgr.projects() if pp.name == "Default")
    w._switch_project(did)                                    # another project
    assert w.dashboard.channel_colors() == {}


@pytest.mark.ui
def test_a_colleagues_colours_never_fix_two_shown_channels_in_one_colour(
        qapp, make_window, colour_state, tmp_path):
    """Upgrade day: this bench shows a, b and c (in its own first-met colours); the
    first colleague's file arrives and gives a the colour c shows here. c moves to a
    free colour at once, and what this bench then fixes holds three different
    colours, on screen and in the file every bench reads."""
    w = make_window()
    p = _solo(w, tmp_path)
    chart = _route_chart(w, ("u1/a", "u1/b", "u1/c"), ("a", "b", "c"))
    shown = {k: _pen(chart._curves[k]) for k in ("u1/a", "u1/b", "u1/c")}
    assert len(set(shown.values())) == 3
    with open(os.path.join(p.path, "source_colors.json"), "w") as fh:
        json.dump({"colors": {"u1/a": shown["u1/c"]}}, fh)
    w._on_project_synced(p.id, ["source_colors.json"])
    on_screen = {k: _pen(chart._curves[k]) for k in shown}
    assert on_screen["u1/a"] == shown["u1/c"] and len(set(on_screen.values())) == 3
    w._pin_channel_colours()
    assert _file(p.path)["colors"] == on_screen
    assert {k: _pen(chart._curves[k]) for k in shown} == on_screen


@pytest.mark.ui
def test_a_hub_project_fixes_colours_only_after_a_sync_and_publishes_at_once(
        qapp, make_window, colour_state, monkeypatch):
    """A hub project waits until its sync can run and has succeeded in this session
    (a bench that wrote first would put its colours over its colleagues'), never
    while one runs, and publishes what it fixed at once (an edit left unpublished
    would stop a bench rolled back to 1.4.2)."""
    w = make_window()
    hp = w._project_mgr.apply_hub_record(dict(_HUB_REC))
    w._switch_project("h1")
    w._colour_pin_timer.stop()
    _route_chart(w)
    spy = _SyncSpy(w, monkeypatch, synced=False)
    path = os.path.join(hp.path, "source_colors.json")
    w._pin_channel_colours()
    assert not os.path.exists(path)                           # not synced yet
    spy.state.update(synced=True, flight=True)
    w._pin_channel_colours()
    assert not os.path.exists(path)                           # a sync is running
    spy.state.update(flight=False, eligible=False)
    w._pin_channel_colours()
    assert not os.path.exists(path)                           # no hub link, no git
    spy.state.update(eligible=True)
    w._pin_channel_colours()
    assert set(_file(hp.path)["colors"]) == {"u1/a"}
    assert spy.synced == ["channel colours"] and spy.touched == []


@pytest.mark.ui
def test_an_offline_hub_project_without_git_gets_no_colours_unasked(
        qapp, make_window, colour_state, monkeypatch):
    """Listed from its cache (at startup before the hub delivers it, after a
    Disconnect) a hub project is still one: no colours before its sync, even where
    the cache folder never got a remote (git missing on the bench)."""
    w = make_window()
    mgr = w._project_mgr
    hp = mgr.apply_hub_record(dict(_HUB_REC))
    mgr._hub_live.discard("h1")
    assert not mgr.is_on_hub("h1") and not os.path.exists(os.path.join(hp.path, ".git"))
    monkeypatch.setattr(w._project_sync, "synced_this_session", lambda pid: True)
    w._switch_project("h1")
    w._colour_pin_timer.stop()
    _route_chart(w)
    w._pin_channel_colours()
    assert not os.path.exists(os.path.join(hp.path, "source_colors.json"))


@pytest.mark.ui
def test_a_clone_with_its_own_remote_gets_no_colours_unasked(qapp, make_window,
                                                             colour_state, tmp_path):
    w = make_window()
    q = _solo(w, tmp_path, "Own clone")
    subprocess.run(["git", "init", "-q", q.path], check=True)
    subprocess.run(["git", "-C", q.path, "remote", "add", "origin",
                    "https://example.invalid/x.git"], check=True)
    _route_chart(w, "u1/b")
    w._pin_channel_colours()
    assert not os.path.exists(os.path.join(q.path, "source_colors.json"))


@pytest.mark.ui
def test_an_entry_of_a_later_version_is_left_alone_without_a_sync(
        qapp, make_window, colour_state, monkeypatch, tmp_path):
    """A shown channel whose entry this version cannot draw: never rewritten, and
    no sync asked for at every run (that would sync the project every 30 s)."""
    w = make_window()
    p = _solo(w, tmp_path)
    _route_chart(w)
    spy = _SyncSpy(w, monkeypatch)
    path = os.path.join(p.path, "source_colors.json")
    with open(path, "w") as fh:
        json.dump({"colors": {"u1/a": {"color": "#010203", "width": 2}}}, fh)
    before = open(path, "rb").read()
    for _ in range(3):
        w._pin_channel_colours()
    assert spy.synced == [] and spy.touched == []
    assert open(path, "rb").read() == before


@pytest.mark.ui
def test_the_colour_fixing_runs_2_s_after_the_first_change_not_the_last(
        qapp, make_window, colour_state):
    """A device that flaps its ports every second (a sink-value readback) must not
    put the colour fixing off for good; a sync's state change also schedules it."""
    w = make_window()
    timer = w._colour_pin_timer
    timer.stop()
    w._schedule_colour_pins()
    time.sleep(0.3)
    w._schedule_colour_pins()                                 # another change
    assert timer.isActive() and timer.remainingTime() < 1900
    timer.stop()
    w._project_sync.changed.emit("")
    assert timer.isActive()
    timer.stop()


@pytest.mark.ui
def test_the_channel_settings_store_a_chosen_colour(qapp, make_window, colour_state,
                                                    monkeypatch, tmp_path):
    import ferrodac.ui.docks as docks
    w = make_window()
    p = _solo(w, tmp_path)
    chart = _route_chart(w)
    spy = _SyncSpy(w, monkeypatch)
    opened = []

    class Dlg:                                         # the ⚙ dialog answers "Red"
        def __init__(self, port, parent=None, stored=""):
            assert port.key == "u1/a"
            opened.append(stored)
        def exec(self):
            return 1
        def name(self):
            return ""
        def color(self):
            return "#e57373"
    monkeypatch.setattr(docks, "SourceSettingsDialog", Dlg)
    w._open_source_settings("u1/a")
    assert opened == [""]                              # the file had none for it
    assert _file(p.path) == {"colors": {"u1/a": "#e57373"}}
    assert _pen(chart._curves["u1/a"]) == "#e57373"
    assert spy.synced == ["channel colours"]           # published at once
    assert not os.path.exists(os.path.join(p.path, "source_names.json"))
    Dlg.color = lambda self: "#102030"
    w._open_source_settings("u1/a")
    assert opened[-1] == "#e57373"                     # compared with the file's
    tmp = os.path.join(p.path, "source_colors.json")
    with open(tmp, "w") as fh:
        json.dump({"colors": {"u1/a": {"color": "#010203", "width": 2}}}, fh)
    w._open_source_settings("u1/a")                    # a later version's entry
    assert "newer ferroDAC" in w.statusBar().currentMessage()
    assert _file(p.path)["colors"]["u1/a"] == {"color": "#010203", "width": 2}
    shown = _pen(chart._curves["u1/a"])                # (not one it can draw)
    with open(tmp, "w") as fh:
        fh.write("{broken")                            # unreadable: refused, kept
    w._open_source_settings("u1/a")
    with open(tmp) as fh:
        assert fh.read() == "{broken"
    assert "not saved" in w.statusBar().currentMessage()
    assert _pen(chart._curves["u1/a"]) == shown


@pytest.mark.ui
def test_a_pull_from_the_history_dialog_applies_the_colours(qapp, make_window,
                                                            colour_state, monkeypatch,
                                                            tmp_path):
    """A clone kept in step by hand gets its colleagues' files through History ▸
    Pull: their colours (and names) show at once, not at the next reopen."""
    import ferrodac.ui.history_view as history_view
    w = make_window()
    p = _solo(w, tmp_path)
    chart = _route_chart(w)
    got = {}

    class Hist:
        def __init__(self, *a, on_pulled=None, **kw):
            got["pulled"] = on_pulled
            self.finished = types.SimpleNamespace(connect=lambda fn: None)
        def show(self):
            pass
    monkeypatch.setattr(history_view, "HistoryDialog", Hist)
    w._open_history()
    with open(os.path.join(p.path, "source_colors.json"), "w") as fh:
        json.dump({"colors": {"u1/a": "#102030"}}, fh)
    with open(os.path.join(p.path, "source_names.json"), "w") as fh:
        json.dump({"names": {"u1/a": "Chamber"}}, fh)
    got["pulled"]()
    assert _pen(chart._curves["u1/a"]) == "#102030"
    assert w.dashboard.source_port("u1/a").name == "Chamber"
