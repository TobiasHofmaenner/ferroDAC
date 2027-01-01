"""A mixed fleet on one shared project (DESIGN §8.5.9, §8.5.11; PR 16).

Benches of 1.4.0 to 1.4.2 and 1.4.6 (the real released code, pinned by commit:
``tests/harness/fleet.py``) and of this checkout run in separate processes, each
with its own data root and settings, on one hub project whose files also travel by
git. They take turns: saves, publishes, git syncs, fresh opens, restarts, offline
edits, File ▸ Open, an upgrade and a rollback. The tests of the arrangement assert that
no arrangement and no content is lost, and that no bench keeps copies aside or says a
colleague changed the layout when only an arrangement moved; those of the merged hub
records, that an edit stays, a question reaches everybody, and a 1.4.x is no worse off;
those of git's merge, that a file which both sides have changed has both changes in it, and
that they come to rest.

These tests are slow (each bench is a process that builds the real MainWindow) and
need the released sources, so they run only when asked for: ``-m fleet`` or
``FERRODAC_FLEET=1`` (``tests/conftest.py``). CI runs them in their own job, with
the release tags fetched. ``FERRODAC_FLEET_CURRENT=<tree>`` runs another build as
the new bench: with the 1.4.2 tree there, every test of the arrangement fails, and with
the 1.4.6 tree every one of the merged records and of git's merge, but the one that nobody
merges for ever: that was so before, and has to stay so.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.harness import fleet
from tests.harness.fleet_bench import PID

pytestmark = [pytest.mark.ui, pytest.mark.fleet]

# The shared layout as a colleague first published it: content only.
CONTENT = {"panels": [
    {"id": "chart-1", "kind": "chart", "title": "Pressure"},
    {"id": "chart-2", "kind": "chart", "title": "Temperature"},
    {"id": "chart-3", "kind": "chart", "title": "Flow"},
    {"id": "group-4", "kind": "group", "title": "Turbo"},
    {"id": "chart-5", "kind": "chart", "title": "Speed", "group": "group-4"},
    {"id": "numeric-6", "kind": "numeric", "title": "Current", "group": "group-4"}],
    "detectors": [], "processors": [], "routes": {}, "default_sink": "chart-1"}
SEED = {"version": 1, "devices": [], "layout": CONTENT, "dock": {}}

# The instrument the 1.4.2 bench B has plugged in: every file B rebuilds lists it
# under "devices" (fleet_bench.op_plug_in). No bench discovers it.
B_INSTRUMENT = {"uuid": "b0b0b0b0b0b04000800000000000b001", "driver": "fake_temp",
                "hardware_id": "SIM-TEMP-B", "friendly": "Bake-out thermometer",
                "friendly_user": True, "options": {}, "rate_hz": 1.0, "sink_values": {}}
# B's window: not A's size, so what B writes is never A's arrangement by accident.
B_SIZE = (1440, 900)

# The words of a notice that says the layout's content changed on another bench, or
# that a dashboard was kept aside.
NOTICE = ("was changed on another bench", "kept aside", "saved aside",
          "could not be shown", "is no longer in this project")


@pytest.fixture(scope="session")
def fleet_cache(tmp_path_factory):
    return os.environ.get("FERRODAC_FLEET_CACHE") or str(tmp_path_factory.mktemp("fleet"))


def _need(cache, *versions):
    """Skip when a release's sources cannot be had here (a shallow clone); with
    FERRODAC_FLEET_REQUIRE=1 (the CI job) that is a failure."""
    for v in versions:
        try:
            fleet.source(v, cache)
        except fleet.Unavailable as exc:
            if os.environ.get("FERRODAC_FLEET_REQUIRE") == "1":
                pytest.fail(str(exc))
            pytest.skip(str(exc))


@pytest.fixture
def world(tmp_path, fleet_cache):
    w = fleet.World(tmp_path / "world", cache=fleet_cache)
    yield w
    w.close()


# -- helpers ---------------------------------------------------------------------------
def _notices(state):
    return [m for m in state["messages"] if any(n in m for n in NOTICE)]


def _same(a, b, tol=0.5):
    from ferrodac.core import arrangement as A
    return A.diff(a, b, tol) == []


def _intent(state):
    """The arrangement a bench means to show: its intent on a version with the
    arrangement engine, else what Qt shows (an older build run as the new bench)."""
    return state["intent"] if state.get("intent") is not None else fleet.shown(state)


def _record(state, name):
    """A bench's arrangement record of layout ``name`` (1.4.3's store); an older
    build run as the new bench has none, which fails here, not with a TypeError."""
    rec = ((state.get("store") or {}).get("layouts") or {}).get(name)
    assert rec is not None, (f"bench {state['bench']} ({state['version']}) keeps no "
                             f"arrangement record of {name}")
    return rec


def _key_of(data):
    return (data or {}).get("arrangement")


def _blob_tree(data, rows):
    """The arrangement the Legacy blobs of a layout file hold, fitted to ``rows``."""
    from ferrodac.core import arrangement as A
    tree, _ = A.tree_from_session(data)
    return A.fit(tree, rows)


def _key_tree(key):
    from ferrodac.core import arrangement as A
    return A.canonical({k: key[k] for k in ("format", "areas", "groups")})


def _drag(bench, panel, dx, group=None, at_least=2.0):
    """A real separator drag (``fleet_bench.op_drag``) that must move the splits of
    its scope (the workspace, or the group box ``group``) by ``at_least`` points on
    this bench, whatever its version: a drag that a dock's minimum size swallows
    would test nothing. Returns how far they moved."""
    r = bench.drag(panel=panel, dx=dx, group=group)
    pts = fleet.moved(fleet.shown({"session": r["before"]}),
                      fleet.shown({"session": r["after"]}), group or "")
    assert at_least <= pts < math.inf, (bench.name, bench.version, panel, dx, group, pts)
    return pts


def _arrange(bench):
    """This bench's own arrangement, made with real mouse drags: the first chart
    narrower, the group box wider (from its left edge: at 1600x1000 the box sits
    at its minimum width, and its second panel at its own), then the group box's
    first panel narrower. Each drag must move its splits (``_drag``)."""
    _drag(bench, "chart-1", -120)
    _drag(bench, "chart-3", -130)
    _drag(bench, "chart-5", -30, group="group-4")


def _rearrange(bench):
    """Another arrangement, made on top of ``_arrange``'s: the second chart
    narrower, the group box's first panel wider."""
    _drag(bench, "chart-2", -60)
    _drag(bench, "chart-5", 30, group="group-4")


def _for_older(data):
    """What a 1.4.3 bench must leave in a shared file for older benches (§8.5.9):
    its ``version``, ``devices``, and the window (``dock.geometry``,
    ``dock.window``)."""
    data = data or {}
    dock = data.get("dock") if isinstance(data.get("dock"), dict) else {}
    return {"version": data.get("version"), "devices": data.get("devices"),
            "geometry": dock.get("geometry"), "window": dock.get("window")}


def _sync(bench):
    """One git sync of the shared project, which must succeed (a failed one backs
    off for five minutes, and the repository would silently fall behind)."""
    res = bench.call("sync")
    assert res["started"] and not res["error"], (bench.name, res)
    return res


def _file(bench, name):
    return bench.py(f"import json\nresult = json.load(open(w._project_mgr.get(PID)"
                    f".layout_path({name!r}), encoding='utf-8'))")


def _kept_aside(world):
    out = []
    for b in (world.dir / "benches").iterdir():
        for root, _d, files in os.walk(b / "data"):
            out += [os.path.join(root, f) for f in files
                    if ".working-" in f or ".restore-failed-" in f]
    return out


def _start(world, name, version, *, open_project=True, size=(1600, 1000)):
    b = world.bench(name, version)
    st = b.start(size=list(size))
    if open_project and st["project"] != PID:
        st = b.switch()
    return b, st


def _restart(world, bench, version=None):
    bench.quit()
    return _start(world, bench.name, version or bench.version)


# -- the alternation (§8.5.9) -----------------------------------------------------------
def _copy_titles(bench, rel):
    """{panel id: title} of a copy a bench kept aside (``rel`` under its data root)."""
    with open(os.path.join(bench.dir, "data", rel), encoding="utf-8") as fh:
        return {p["id"]: p["title"] for p in json.load(fh)["layout"]["panels"]}


class _Copies:
    """The copies a bench keeps aside, checked against 1.4.2's content rule: a
    session is kept aside at a reopen only when it holds content this bench wrote
    itself and a colleague's later content replaced it (``reopen_choice``:
    "changed elsewhere" with ``wrote``). Each such copy holds this bench's own last
    write, so nothing is lost; an arrangement never causes one."""

    def __init__(self, bench_name):
        self.name, self.seen, self.wrote = bench_name, set(), None

    def wrote_content(self, titles):
        self.wrote = dict(titles)

    def check(self, bench, state, colleague_wrote: bool, where):
        new = sorted(set(state["kept_aside"]) - self.seen)
        if not colleague_wrote or self.wrote is None:
            assert not new, (self.name, where, new)
        else:
            assert len(new) <= 1, (self.name, where, new)
            for rel in new:
                assert _copy_titles(bench, rel) == self.wrote, (self.name, where, rel)
        self.seen |= set(new)
        if colleague_wrote:
            self.wrote = None


@pytest.mark.parametrize("upgraded,keyed,own", [
    pytest.param(True, True, False, id="upgraded-shared-key"),
    pytest.param(True, False, False, id="upgraded-no-key"),
    pytest.param(False, True, False, id="fresh-shared-key"),
    pytest.param(False, False, True, id="fresh-no-key"),
    pytest.param(False, False, False, id="fresh-no-key-pinned")])
def test_a_142_and_a_143_bench_take_turns_on_one_layout(world, fleet_cache, upgraded,
                                                        keyed, own):
    """Ten rounds on one hub layout whose file also travels by git. The 1.4.2 bench
    B (another window size, an instrument plugged in) takes A's changes in
    (records, git), reopens (every third round: restarts), and its autosave
    rewrites the file with its own arrangement, window and devices and without the
    key (bug b), which its git sync pushes; in rounds 1, 4 and 7 it drags a
    separator first, and in rounds 2, 5 (offline) and 9 it also edits content,
    published. In rounds 3 and 8 a 1.4.2 bench that never had the project opens it
    fresh and syncs. The 1.4.3 bench A takes it all in, reopens (every third
    round: restarts) and edits content every round, twice in round 6, once
    offline.

    A is upgraded from 1.4.2 (its own 1.4.2 arrangement is what it shows) or
    fresh. The layout either has a shared arrangement (A made it with File ▸ Add
    Layout, so its file has the key) or none: then A shows the arrangement it
    pinned (rule 2: its 1.4.2 one when upgraded, else the blob of B's last
    publish, which its first open of the layout decoded: "pinned") or its own
    (``local``, "fresh-no-key").

    Asserted every round: A's arrangement never changes (its intent, and what Qt
    shows), although the file it takes in holds another; with a key, A's content
    write puts the key back into the file, the record and the repository, with
    Legacy blobs that hold that arrangement, and without one A never writes a
    key; A's write keeps the file's version, devices and window (B's) in all
    three; every content edit reaches the other bench; B publishes once per content
    edit (offline: once, unsent, and once at the reconnect) and never otherwise, and A
    does too, but for one record that tells the hub what only git has brought (B's
    rewritten file; offline A does not try); A shows a notice only after B changed content, and no
    arrangement news line; a bench keeps a copy aside only by 1.4.2's content
    rule (``_Copies``)."""
    from ferrodac.core import arrangement as A
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    if upgraded:                                     # A ran 1.4.2 first, arranged
        a, st = _start(world, "A", "1.4.2")          # "Main" its own way, quit
        _arrange(a)
        a.autosave()
        _sync(a)
        shown_142 = fleet.shown(a.state())
        a.quit()
    b, _ = _start(world, "B", "1.4.2", size=B_SIZE)
    b.plug_in(entries=[B_INSTRUMENT])
    b.autosave()
    pinned = not (upgraded or keyed or own)
    if pinned:                                       # B published the layout last:
        b.rename(panel="chart-1", title="Pressure B0")   # the record A gets first
        b.autosave()                                 # holds B's blob
        b_wrote = fleet.titles(b.state())
    _sync(b)
    a, st = _start(world, "A", fleet.CURRENT)
    if pinned:                                       # A's first open of the layout:
        rec = _record(st, "Main")                    # rule 3 decodes the blob, once
        assert rec["from"] == "blob" and _same(rec["shared"], fleet.shown(st)), rec
    if upgraded:                                     # the upgrade changes nothing on
        assert fleet.max_points(fleet.shown(st), shown_142) <= 1.0   # screen (G6),
        rec = _record(st, "Main")                    # lights no chip, names no
        assert rec.get("local") is None and rec["from"] == "blob"    # shared one
        assert not [m for m in st["messages"] if "with the arrangement" in m]
    a.deliver()
    _sync(a)
    st = a.reopen()
    name = "Main"
    if keyed:
        (_rearrange if upgraded else _arrange)(a)
        name = "Bake-out"
        st = a.add_layout(name=name)
        _sync(a)
        key = _key_of(_file(a, name))
        assert key is not None and key["shared_by"] == "bench-A"
        b.deliver()
        b.open_layout(name=name)                    # B opens the new layout
        b.autosave()
        _sync(b)
    elif own:
        _arrange(a)                                  # A's own arrangement (local)
        assert a.wait_autosave()                     # the gesture's save
        st = a.state()
    rec = _record(st, name)
    if not keyed:                                    # what holds A's arrangement:
        assert (rec.get("local") is not None) == own, rec   # its own, or rule 2
    intent0, shown0 = _intent(st), fleet.shown(st)
    assert st["layout"] == name
    titles = dict(fleet.titles(st))
    copies = {"A": _Copies("A"), "B": _Copies("B")}
    if pinned:
        copies["B"].wrote_content(b_wrote)
    fresh = other = 0

    for i in range(1, 11):
        b_edits = i in (2, 5, 9)
        sent = {n: len(world.hub.published(n)) for n in ("A", "B")}
        unsent = {n: len(world.hub.unsent(n)) for n in ("A", "B")}
        # -- B (1.4.2): takes A's changes in, reopens, writes its own arrangement
        b.deliver()
        _sync(b)
        b, st_b = _restart(world, b) if i % 3 == 0 else (b, b.reopen())
        assert st_b["layout"] == name, (i, st_b["layout"])
        assert fleet.titles(st_b) == titles, (i, fleet.titles(st_b), titles)
        copies["B"].check(b, st_b, colleague_wrote=i > 1, where=i)   # A: every round
        b.autosave()                                 # device activity: bug b
        if i in (1, 4, 7):                           # B rearranges its own screen
            _drag(b, "chart-2", 50 if i == 4 else -50)
            b.autosave()
        if b_edits:
            if i == 5:
                b.offline()
            titles["chart-1"] = f"Pressure B{i}"
            b.rename(panel="chart-1", title=titles["chart-1"])
            b.autosave()
            copies["B"].wrote_content(titles)
            if i == 5:
                b.online()                           # the edit goes up at reconnect
        _sync(b)
        if i in (3, 8):                              # a 1.4.2 bench opens it fresh
            fresh += 1
            f, st_f = _start(world, f"F{fresh}", "1.4.2")
            assert not st_f["kept_aside"] and not _notices(st_f), st_f["messages"]
            assert fleet.titles(st_f) == titles, i
            f.autosave()
            _sync(f)
            f.quit()

        # -- A (1.4.3): takes it all in, reopens, edits content
        a.deliver()
        _sync(a)
        a, st = _restart(world, a) if i % 3 == 1 else (a, a.reopen())
        assert st["layout"] == name, (i, st["layout"])
        assert _same(_intent(st), intent0, tol=0.01), (i, _intent(st), intent0)
        assert fleet.max_points(fleet.shown(st), shown0) <= 0.5, (i, fleet.shown(st))
        assert fleet.titles(st) == titles, (i, fleet.titles(st), titles)
        if not b_edits:
            assert not _notices(st), (i, st["messages"])
        assert not [m for m in st["messages"] if "with the arrangement" in m], i
        copies["A"].check(a, st, colleague_wrote=b_edits, where=i)
        taken_in = _file(a, name)                    # the file as an older bench wrote it
        older = _for_older(taken_in)
        assert older["version"] == 1 and older["geometry"], (i, older)   # B's (F's in
        assert older["devices"] == ([] if i in (3, 8) else [B_INSTRUMENT]), i  # 3, 8)
        other += bool(A.diff(_blob_tree(taken_in, fleet.rows(st)), intent0))
        if i == 7:
            a.offline()
        for panel, base in ([("chart-2", "Temperature"), ("chart-3", "Flow")]
                            if i == 6 else [("chart-2", "Temperature")]):
            titles[panel] = f"{base} A{i}"           # round 6: two edits, two publishes
            a.rename(panel=panel, title=titles[panel])
            a.autosave()
            a.deliver()                              # the hub's answer (offline: none)
        copies["A"].wrote_content(titles)
        if i == 7:
            a.online()                               # the edit goes up at reconnect
        _sync(a)
        on_disk = _file(a, name)
        rec = world.record_layout(name)
        remote = world.remote_layout(name)
        for where, got in (("file", on_disk), ("record", rec), ("repository", remote)):
            assert _for_older(got) == older, (i, where, _for_older(got), older)
            if keyed:
                assert _key_of(got) == key, (i, where)
                assert _same(_blob_tree(got, fleet.rows(st)), _key_tree(key)), (i, where)
            else:
                assert _key_of(got) is None, (i, where)
        assert {p["id"]: p["title"] for p in rec["layout"]["panels"]} == titles, i
        # one publish per content edit, on both sides: no restore, reopen, restart,
        # echo or arrangement write publishes (#20's guard, §8.5.4's restore); an edit
        # made offline goes up once at the reconnect. And A, once, what came by git
        # alone: the layout as it was before A's edit
        by_a = world.hub.published("A")[sent["A"]:]
        if len(by_a) > (2 if i == 6 else 1):
            assert json.loads(by_a.pop(0)["record"]["layouts"][name]) == taken_in, i
        assert len(by_a) == (2 if i == 6 else 1), i
        assert not world.hub.unsent("A"), i
        assert len(world.hub.published("B")) - sent["B"] == (1 if b_edits else 0), i
        assert len(world.hub.unsent("B")) - unsent["B"] == (1 if i == 5 else 0), i

    # the older benches' writes held another arrangement than A's in most rounds
    # (all but the fresh benches' defaults, when A shows a default too): rule 2 (or
    # A's own) had something to resist
    assert other >= 8, other
    print(f"rounds in which A took in another arrangement than its own: {other}")
    b.deliver()
    _sync(b)
    st_b = b.reopen()
    assert fleet.titles(st_b) == titles
    st = a.reopen()
    assert fleet.titles(st) == titles and _same(_intent(st), intent0, tol=0.01)


# -- one step each (§8.5.11) ------------------------------------------------------------
def _keyed_layout(world, bench_name="A", name="Bake-out"):
    """Bench ``bench_name`` (this checkout) arranges the seeded dashboard with real
    drags and makes it the layout ``name`` with File ▸ Add Layout, so its file
    carries the shared arrangement. Returns (bench, its state, the key)."""
    a, st = _start(world, bench_name, fleet.CURRENT)
    _arrange(a)
    st = a.add_layout(name=name)
    _sync(a)
    key = _key_of(_file(a, name))
    assert key is not None
    return a, st, key


@pytest.mark.parametrize("old", ["1.4.0", "1.4.1", "1.4.2"])
def test_an_older_bench_opening_the_layout_fresh_costs_the_143_bench_nothing(
        world, fleet_cache, old):
    """The data-safety review's probe, inverted. A bench of an older version that
    never had the project opens it fresh: its autosave writes its side-by-side
    default over the file and drops the key (bug b; 1.4.0 publishes it at once),
    and its git sync pushes that. The 1.4.3 bench that made the layout takes it in
    (record and git) and reopens: no notice, no copy kept aside, its arrangement and
    the content as they were. Its next content write puts the key back, with
    Legacy blobs (the group box's too) that hold it."""
    _need(fleet_cache, old)
    world.seed({"Main": SEED})
    a, st, key = _keyed_layout(world)
    intent0, shown0, titles = _intent(st), fleet.shown(st), fleet.titles(st)
    f, st_f = _start(world, "F", old, open_project=False)
    f.deliver()
    st_f = f.switch()                                # a fresh open: the first layout
    assert st_f["layout"] == "Bake-out" and not st_f["kept_aside"]
    f.autosave()
    _sync(f)
    assert _key_of(world.remote_layout("Bake-out")) is None      # bug b, pushed
    a.deliver()
    _sync(a)
    assert _key_of(_file(a, "Bake-out")) is None
    for st in (a.reopen(), _restart(world, a)[1]):
        a = world.benches[-1] if a.proc.poll() is not None else a
        assert not st["kept_aside"] and not _notices(st), st["messages"]
        assert _same(_intent(st), intent0, tol=0.01)
        assert fleet.max_points(fleet.shown(st), shown0) <= 0.5
        assert fleet.titles(st) == titles
    a = [b for b in world.benches if b.name == "A"][0]
    a.rename(panel="chart-3", title="Flow (l/min)")
    a.autosave()
    _sync(a)
    for got in (_file(a, "Bake-out"), world.record_layout("Bake-out"),
                world.remote_layout("Bake-out")):            # the key, and blobs that
        assert _key_of(got) == key                           # hold it (the group box's
        assert _same(_blob_tree(got, fleet.rows(st)), _key_tree(key))   # too: not the
    #                                                          older bench's default)


@pytest.mark.parametrize("old", ["1.4.0", "1.4.1", "1.4.2"])
def test_an_older_bench_opens_a_layout_143_made_with_its_own_window_and_devices(
        world, fleet_cache, old):
    """File ▸ Open Layout on an older bench, of a layout 1.4.3 made: the file has no
    window and no devices (``"devices": []``), so the older bench keeps its own
    window and requests no device; it applies the Legacy blob, which holds the
    shared arrangement (at the sharer's size: the same size here)."""
    _need(fleet_cache, old)
    world.seed({"Main": SEED})
    a, st, key = _keyed_layout(world)
    data = _file(a, "Bake-out")
    assert data["devices"] == [] and "geometry" not in data["dock"] \
        and "window" not in data["dock"]
    b, st_b = _start(world, "B", old, size=(1500, 950))
    window = st_b["window"]
    b.deliver()
    st_b = b.open_layout(name="Bake-out")
    assert st_b["window"] == window
    assert not [u for req in st_b["device_requests"] for u in req], st_b["device_requests"]
    assert fleet.titles(st_b) == fleet.titles(st)
    from ferrodac.core import arrangement as A
    want = _key_tree(key)
    got = fleet.shown(st_b)
    top = {**want, "groups": {}}                     # 1.4.2's own group restore is
    assert fleet.max_points({**got, "groups": {}}, top) <= 3.0, A.errors(top, got)
    #                                                 bug a: the top level only


def test_a_140_bench_publishing_at_every_autosave_costs_the_143_bench_nothing(
        world, fleet_cache):
    """1.4.0 republishes the open layout at every autosave, rebuilt from its own
    session: without the key, with its arrangement, window and devices. While it
    shows the layout's latest content (File ▸ Open each round), the 1.4.3 bench
    gets each of those records with no notice and no copy kept aside, its
    arrangement unchanged, and each content write of its own puts the key back.

    1.4.0's own bug #20 (fixed in 1.4.1) is a last round: it reopens its stale
    session and republishes it over the 1.4.3 bench's last edit. The 1.4.3 bench
    then shows that content with a notice and keeps its own edit in a copy
    (1.4.2's content rule), and its arrangement still does not move."""
    _need(fleet_cache, "1.4.0")
    world.seed({"Main": SEED})
    a, st, key = _keyed_layout(world)
    intent0, titles = _intent(st), fleet.titles(st)
    b, _ = _start(world, "B", "1.4.0", size=(1300, 800))
    before = len(world.hub.published("B"))
    for i in range(4):
        b.deliver()
        _sync(b)
        b.open_layout(name="Bake-out")               # the latest content
        b.autosave()                                 # 1.4.0: a publish, every time
        _sync(b)
        assert _key_of(world.record_layout("Bake-out")) is None
        a.deliver()
        _sync(a)
        st = a.reopen()
        assert not st["kept_aside"] and not _notices(st), (i, st["messages"])
        assert _same(_intent(st), intent0, tol=0.01), i
        assert fleet.titles(st) == titles, i
        titles["chart-3"] = f"Flow {i}"
        a.rename(panel="chart-3", title=titles["chart-3"])
        a.autosave()
        _sync(a)
        assert _key_of(world.record_layout("Bake-out")) == key, i
    assert len(world.hub.published("B")) - before >= 4   # it is 1.4.0's behaviour
    mine = dict(titles)
    b.deliver()
    st_b = b.reopen()                               # 1.4.0: its own session wins…
    assert fleet.titles(st_b) != mine
    b.autosave()                                    # …and goes out over A's edit
    a.deliver()
    st = a.reopen()
    assert fleet.titles(st) == fleet.titles(st_b)
    assert _notices(st) and len(st["kept_aside"]) == 1
    with open(os.path.join(a.dir, "data", st["kept_aside"][0]), encoding="utf-8") as fh:
        assert {p["id"]: p["title"] for p in json.load(fh)["layout"]["panels"]} == mine
    assert _same(_intent(st), intent0, tol=0.01)


# -- export settings with a theme (DESIGN §14, 2026-12-18) on an older bench ---------
# The layout as a bench with export themes writes it once its export settings were
# edited: the project default and one chart's override carry "theme".
THEMED = {**CONTENT,
          "export_default": {"width": 1200, "height": 0, "dpi": 150, "theme": "dark"},
          "panels": [dict(p, export_spec={"width": 800, "height": 0, "dpi": 96,
                                          "theme": "light"})
                     if p["id"] == "chart-1" else dict(p) for p in CONTENT["panels"]]}


# the releases that predate the export theme (1.4.5 brought it): the ones that do
# not know the key, and so must keep it untouched
THEMELESS = sorted(v for v in fleet.RELEASES
                   if tuple(int(x) for x in v.split(".")) < (1, 4, 5))


@pytest.mark.parametrize("old", THEMELESS)
def test_an_older_bench_keeps_the_export_theme_it_does_not_know(world, fleet_cache, old):
    """A layout whose export settings carry "theme" opens on every older bench
    without a notice or a copy kept aside; the bench keeps both dicts verbatim (its
    exports ignore the key: they stay dark), and its next content write saves and
    pushes them with the theme. Its own export dialog's OK writes the spec without
    "theme" (DESIGN §14: the newer bench then exports that chart in the project's
    theme)."""
    _need(fleet_cache, old)
    world.seed({"Main": {**SEED, "layout": THEMED}})
    b, st = _start(world, "B", old)
    assert st["layout"] == "Main", st["layout"]
    assert not st["kept_aside"] and not _notices(st), st["messages"]
    got = b.py("d = w.dashboard\n"
               "p = d.panel('chart-1')\n"
               "result = {'default': d.export_default, 'spec': p.export_spec,\n"
               "          'eff': d.export_spec_for(p)}")
    assert got["default"] == THEMED["export_default"]
    assert got["spec"]["theme"] == "light" and got["eff"]["width"] == 800
    b.rename(panel="chart-2", title="Temperature (C)")
    b.autosave()
    _sync(b)
    for data in (_file(b, "Main"), world.remote_layout("Main")):
        layout = data["layout"]
        assert {p["id"]: p["title"] for p in layout["panels"]}["chart-2"] \
            == "Temperature (C)"
        assert layout["export_default"] == THEMED["export_default"]
        spec = next(p for p in layout["panels"] if p["id"] == "chart-1")["export_spec"]
        assert spec == THEMED["panels"][0]["export_spec"]
    ok = b.py("from ferrodac.ui.panels import ExportConfigDialog\n"
              "d = w.dashboard\n"
              "dlg = ExportConfigDialog(d.export_spec_for(d.panel('chart-1')), None, w,\n"
              "                         overridable=True, overriding=True)\n"
              "result = dlg.result_spec()\n"
              "dlg.deleteLater()")
    assert ok["width"] == 800 and "theme" not in ok


def test_a_rollback_to_142_and_the_upgrade_back_lose_no_arrangement(world, fleet_cache):
    """One machine: 1.4.3, rolled back to 1.4.2, upgraded again (§8.5.4). 1.4.2 shows
    this bench's own arrangement of the open layout (from working.json), never
    touches the arrangement store, and drops the key of the file it rewrites.
    A drag made under 1.4.2 is what the upgrade back shows, as this bench's own
    (``local``), with no notice, no arrangement news line and no copy kept aside;
    the shared arrangement is still the key's, the arrangement it replaced is kept
    as ``before``, and the next content write restores the key, with its blobs, in
    the file, the record and the repository, and keeps the window 1.4.2 wrote."""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    a, st, key = _keyed_layout(world)
    _drag(a, "chart-2", -80)                        # this bench's own (local)
    assert a.wait_autosave()                        # the drag's save (1.5 s debounce)
    st = a.state()
    mine, titles = _intent(st), fleet.titles(st)
    rec = _record(st, "Bake-out")
    assert rec["local"] is not None and _same(rec["local"], mine, tol=0.01)
    store_path = a.py("result = w._arrangement_store().path")
    a.quit()
    with open(store_path, "rb") as fh:
        store_bytes = fh.read()

    a, st = _start(world, "A", "1.4.2")             # the rollback: this bench's own
    assert st["layout"] == "Bake-out" and fleet.titles(st) == titles
    got, top = fleet.shown(st), {"groups": {}}      # arrangement, with 1.4.2's own
    assert fleet.max_points({**got, **top}, {**mine, **top}) < \
        fleet.max_points({**got, **top}, {**_key_tree(key), **top})   # restore flaws
    a.autosave()
    assert _key_of(_file(a, "Bake-out")) is None    # 1.4.2 drops it (bug b)
    _drag(a, "chart-1", 150)                        # a change made under 1.4.2
    a.autosave()
    st = a.state()
    under_142 = fleet.shown(st)
    a.quit()
    with open(store_path, "rb") as fh:
        assert fh.read() == store_bytes             # 1.4.2 never touches the store

    a, st = _start(world, "A", fleet.CURRENT)       # the upgrade back
    assert st["layout"] == "Bake-out" and fleet.titles(st) == titles
    assert not st["kept_aside"] and not _notices(st), st["messages"]
    assert not [m for m in st["messages"] if "with the arrangement" in m]
    assert _same(_intent(st), under_142, tol=0.5)
    rec = _record(st, "Bake-out")
    assert _same(rec["local"], under_142, tol=0.5)
    assert _same(rec["shared"], _key_tree(key), tol=0.01)
    assert rec["before"]["why"] == "older version" and _same(rec["before"]["tree"], mine)
    older = _for_older(_file(a, "Bake-out"))        # as 1.4.2 rewrote it, window and all
    assert older["geometry"], older
    a.rename(panel="chart-3", title="Flow (after the upgrade)")
    a.autosave()
    _sync(a)
    for got in (_file(a, "Bake-out"), world.record_layout("Bake-out"),
                world.remote_layout("Bake-out")):
        assert _key_of(got) == key and _for_older(got) == older
        assert _same(_blob_tree(got, fleet.rows(st)), _key_tree(key))
    assert not a.state()["kept_aside"]


def test_two_shares_and_competing_restores_converge_on_the_later_one(world, fleet_cache):
    """Two 1.4.3 benches each give the layout a shared arrangement (File ▸ Add
    Layout, replacing it: A's first, then C's, stamped later); a 1.4.2 bench drops
    the key. A takes in both records: C's later key, and one without a key, which only
    says that its author does not know keys. So A keeps C's in the file, shows it at its
    reopen, and its next content write puts it back into the record. Both end on it, and
    so do the file, the record and the repository, with the Legacy blob of the workspace.
    (A group box's own is the last bench's that wrote it, DESIGN §8.6.3: only 1.4.0 to
    1.4.2 read it.)"""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    a, st_a0, key_a = _keyed_layout(world)
    wrote = [fleet.titles(st_a0)]                   # every content A and C wrote
    c, st_c = _start(world, "C", fleet.CURRENT, open_project=False)
    c.deliver()
    c.switch()
    st_c = c.open_layout(name="Bake-out")
    assert _same(_intent(st_c), _key_tree(key_a), tol=0.01)
    _drag(c, "chart-1", 150)
    _drag(c, "chart-5", 40, group="group-4")
    st_c = c.add_layout(name="Bake-out")            # replaces it: a second Share
    key_c = _key_of(_file(c, "Bake-out"))
    from ferrodac.core import arrangement as A
    assert key_c["shared_by"] == "bench-C"
    assert A.parse_stamp(key_c["shared_at"]) > A.parse_stamp(key_a["shared_at"])
    assert A.diff(_key_tree(key_a), _key_tree(key_c))
    _sync(c)
    b, _ = _start(world, "B", "1.4.2", open_project=False)
    b.deliver()
    b.switch()
    b.open_layout(name="Bake-out")
    b.rename(panel="numeric-6", title="Current (A)")
    b.autosave()                                     # published without a key
    _sync(b)
    assert _key_of(world.record_layout("Bake-out")) is None
    a.deliver()
    _sync(a)
    st_a = a.reopen()                                # …and shows it
    assert _same(_intent(st_a), _key_tree(key_c), tol=0.01)
    assert any("bench-C" in m and "with the arrangement" in m for m in st_a["messages"])
    a.rename(panel="chart-3", title="Flow (A)")
    a.autosave()                                     # restores what A knows: C's
    _sync(a)
    wrote.append(fleet.titles(a.state()))
    assert _key_of(world.record_layout("Bake-out")) == key_c
    c.deliver()
    _sync(c)
    st_c = c.reopen()
    assert _same(_intent(st_c), _key_tree(key_c), tol=0.01)  # the later one stays
    c.rename(panel="chart-2", title="Temperature (C)")
    c.autosave()
    _sync(c)
    wrote.append(fleet.titles(c.state()))
    assert _key_of(world.record_layout("Bake-out")) == key_c
    a.deliver()
    _sync(a)
    st_a = a.reopen()
    assert _same(_intent(st_a), _key_tree(key_c), tol=0.01)
    a.rename(panel="chart-3", title="Flow (A again)")
    a.autosave()
    _sync(a)
    for got in (_file(a, "Bake-out"), world.record_layout("Bake-out"),
                world.remote_layout("Bake-out")):    # C's key, and a blob that holds it
        assert _key_of(got) == key_c
        blob, want = _blob_tree(got, fleet.rows(st_a)), _key_tree(key_c)
        assert _same({**blob, "groups": want["groups"]}, want)
    for path in _kept_aside(world):                 # 1.4.2's content rule only: what
        with open(path, encoding="utf-8") as fh:    # a bench wrote itself and a
            held = {p["id"]: p["title"]               # colleague's later content
                    for p in json.load(fh)["layout"]["panels"]}   # replaced
        assert held in wrote, path


# -- records during a git sync (§8.5.18; fixed in 1.4.6, §8.2) ---------------------------
class SyncRaced(AssertionError):
    """A git sync failed while hub records were applied during it."""


@pytest.mark.parametrize("version", [
    pytest.param("1.4.2", marks=pytest.mark.xfail(raises=SyncRaced, strict=False, reason=(
        "1.4.2 to 1.4.5: hub records applied while a git sync runs make its merge "
        "refuse the changed files ('Merge with strategy ort failed.', once 'fatal: "
        "stash failed'), and the sync backs off for five minutes; XPASS: not in these "
        "tries"))),
    fleet.CURRENT])
def test_records_applied_while_a_git_sync_runs_do_not_fail_it(world, fleet_cache,
                                                              version):
    """What ``op_deliver`` keeps out of the other tests: a colleague (Q) edits the
    layout three times (three records) and pushes, and the bench P (1.4.2, or this
    checkout) starts a git sync and takes the records while it runs, as a real hub
    delivers them: 10 to 80 ms apart, one spacing per try. Four tries. This checkout
    commits what the records wrote and merges again (DESIGN §8.2, "Written during a
    sync"): every sync succeeds and ends with the last record's content, here and in
    the repository. 1.4.2's sync fails: its expected failure, with its message."""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    p, _ = _start(world, "P", version)
    q, _ = _start(world, "Q", fleet.CURRENT)
    p.autosave()
    _sync(p)
    q.deliver()
    _sync(q)
    tries = []
    for k, gap in enumerate((0.01, 0.03, 0.05, 0.08)):
        for j, panel in enumerate(("chart-3", "numeric-6", "chart-2")):
            q.rename(panel=panel, title=f"Try {k}.{j}")
            q.autosave()
            q.deliver()                          # (the hub's answer: the next may go)
        _sync(q)
        r = p.deliver_during_sync(gap=gap)
        tries.append(r)
        assert r["started"] and r["applied"] == 3 and r["during"] >= 1, tries  # set up
        if r["error"]:
            raise SyncRaced(f"try {k} ({gap * 1000:.0f} ms apart): {r['error']} ({tries})")
        if version == fleet.CURRENT:
            _sync(p)                             # nothing backs off; what is left goes up
            here, record, repo = (fleet.titles({"session": got}) for got in (
                _file(p, "Main"), world.record_layout("Main"), world.remote_layout("Main")))
            assert here == record == repo and here["chart-2"] == f"Try {k}.2", tries
    st = p.reopen()
    assert fleet.titles(st)["chart-2"] == "Try 3.2", fleet.titles(st)


# -- hub records that are merged (1.5.0, DESIGN §8.2) -------------------------------------
def _side_by_side(*calls):
    """Two worlds at the same time (within one, commands run one at a time: ``FileHub``)."""
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(fn) for fn in calls]]


def _edit(bench, **titles):
    """The user of ``bench`` gives charts another title: ``chart_1="..."``."""
    for panel, title in titles.items():
        bench.rename(panel=panel.replace("_", "-"), title=title)
    bench.autosave()


def _meet(*benches, sync=True):
    """What everybody has done reaches everybody, by the hub and by git, until nobody has
    anything to say any more."""
    for n in range(12):
        came = sum([b.deliver() for b in benches])
        if n > 1 and not came:
            return
        for b in benches if sync else ():
            _sync(b)
    raise AssertionError("they go on answering each other")


def _in_record(world):
    return fleet.titles({"session": world.record_layout("Main")})


def _asked(layout):
    """The questions that are open in a layout file: {field: the values}. (The entry of one
    that somebody has answered by an edit stays in the file until the next merge.)"""
    from ferrodac.core.sharedstate import classify, open_conflicts
    return {c["field"]: {v.get("value") for v in c["values"]}
            for c in open_conflicts(classify("layouts/Main.json").schema, layout)}


def _bookmark(bench, name):
    """A campaign window with a name, as the navigator adds one."""
    bench.py(f"p = w._project_mgr.get(PID)\np.add_window({name!r}, 1.0, 2.0)\n"
             "w._republish_if_hub(p)\nsettle()")


def _bookmarks(world):
    return [w["name"] for w in world.hub.record().get("windows") or []]


TOLD = "meets a colleague's", "meet a colleague's"


@pytest.mark.parametrize("old", ["1.4.0", "1.4.6"])
def test_a_1_4_x_bench_is_no_worse_off_beside_this_version(world, fleet_cache, tmp_path, old):
    """The same six steps twice: bench B of a release works beside A, which is a 1.4.6 in
    the one world and this checkout in the other. Each step has an edit on both sides
    before either has seen the other's: whose record is first is whose the hub takes.

    What B does is in the project as often as beside a 1.4.6, and it reads of a colleague's
    change only where there is one. A loses nothing any more beside a 1.4.6. A 1.4.0 puts
    its whole screen over the layout whenever it opens it: that undoes what A did, as
    before, but now A is told."""
    _need(fleet_cache, old, "1.4.6")

    def work(world, other):
        world.seed({"Main": SEED})
        a, b = _start(world, "A", other)[0], _start(world, "B", old)[0]
        _meet(a, b)
        a.reopen(), b.reopen()
        steps, seen = [], _in_record(world)

        def step(ours, theirs):
            nonlocal seen
            _meet(a, b)
            had, st_a, st_b = {**seen, theirs[0]: theirs[1]}, a.reopen(), b.reopen()
            _meet(a, b)                     # (a 1.4.0 has published its screen again)
            seen = _in_record(world)
            assert fleet.titles(st_b) == seen, (other, len(steps), st_b["messages"])
            steps.append({
                "a": seen[ours[0]] == ours[1], "b": seen[theirs[0]] == theirs[1],
                "came": {k for k in seen if seen[k] != had[k]},     # to what B had
                "told": [m for m in st_b["messages"] if any(n in m for n in NOTICE)],
                "all": st_b["messages"],
                "told_a": st_a["messages"] + a.state()["messages"]})

        def edit(bench, panel, title):
            _edit(bench, **{panel.replace("-", "_"): title})
            return panel, title
        mine = edit(a, "chart-2", "T 1")                    # 1: A's is first
        step(mine, edit(b, "chart-1", "P 1"))
        his = edit(b, "chart-1", "P 2")                     # 2: B's is first
        step(edit(a, "chart-2", "T 2"), his)
        b.offline()                                         # 3: B has no link for a while
        his, mine = edit(b, "chart-1", "P 3"), edit(a, "chart-2", "T 3")
        b.online()
        step(mine, his)
        a.offline()                                         # 4: and now A
        mine, his = edit(a, "chart-2", "T 4"), edit(b, "chart-1", "P 4")
        a.online()
        step(mine, his)
        his = edit(b, "chart-3", "F of B")                  # 5: the same chart
        step(edit(a, "chart-3", "F of A"), his)
        _meet(a, b)
        step(("chart-3", _in_record(world)["chart-3"]),     # 6: B alone
             edit(b, "chart-5", "S 6"))
        return steps, a.py("result = w._project_mgr.get(PID).version")

    here = fleet.World(tmp_path / "beside-1.4.6", cache=fleet_cache)
    try:
        (now, v), (then, _v) = _side_by_side(lambda: work(world, fleet.CURRENT),
                                             lambda: work(here, "1.4.6"))
    finally:
        here.close()
    for i, (n, t) in enumerate(zip(now, then, strict=True), 1):
        assert n["a"] or old == "1.4.0" and any(
            "gone again" in m for m in n["told_a"]), (
                i, "an edit of this version is gone", n)
        assert n["b"] >= t["b"] or i == 5, (i, "B lost more than beside a 1.4.6", n, t)
        assert bool(n["told"]) <= bool(n["came"]), (i, "told of a change nobody made", n)
        assert not [m for m in n["all"] if "decision" in m], (i, n)
    assert not all(t["a"] for t in then)            # (what the merge is for)
    if old != "1.4.0":
        assert _in_record(world)["chart-3"] == "F of A"     # the newer one is in force
    assert v == world.hub.record()["version"]


@pytest.mark.parametrize("what", ["a title", "a new chart"])
def test_an_open_layout_leaves_a_colleague_s_changes(world, fleet_cache, what):
    """A and B, both of this version, have the same layout open, and nobody opens it again. B
    edits another chart than A did. (Up to 1.4.6 an autosave wrote the whole screen.)"""
    world.seed({"Main": SEED})
    a, b = (_start(world, name, fleet.CURRENT)[0] for name in "AB")
    _meet(a, b, sync=False)
    a.reopen(), b.reopen()
    _meet(a, b, sync=False)
    if what == "a title":
        _edit(a, chart_1="by A")
    else:                                   # both at the same time: with the same id
        for bench in (a, b):
            bench.add_panel(kind="chart", title=f"new, by {bench.name}")
            bench.autosave()
    _meet(a, b, sync=False)
    before = set(_in_record(world).values())
    if not {"by A"} <= before and not {"new, by A", "new, by B"} <= before:
        pytest.fail(f"not even merged: {before}")       # (that is not the expected failure)
    _edit(b, chart_2="by B")
    _meet(a, b, sync=False)
    after = set(_in_record(world).values())
    assert after == before - {"Temperature"} | {"by B"}


def test_back_to_1_4_6_with_a_file_that_has_more_than_the_screen(world, fleet_cache):
    """A's change is in B's layout file and not on B's screen, and B has saved an edit since.
    1.4.6 on B's PC has to show the file: it writes its whole screen with every save, so the
    next edit would take A's change back."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED})
    a, b = (_start(world, name, fleet.CURRENT)[0] for name in "AB")
    _meet(a, b, sync=False)
    _edit(a, chart_1="by A")
    _meet(a, b, sync=False)
    _edit(b, chart_2="by B")
    assert fleet.titles(b.state())["chart-1"] != "by A"
    _meet(a, b, sync=False)
    b, st = _restart(world, b, "1.4.6")
    want = {"chart-1": "by A", "chart-2": "by B"}
    assert want.items() <= fleet.titles(st).items() and not st["kept_aside"], st["messages"]
    _edit(b, chart_3="by 1.4.6")
    _meet(a, b, sync=False)
    want["chart-3"] = "by 1.4.6"
    assert want.items() <= _in_record(world).items()
    b, st = _restart(world, b, fleet.CURRENT)
    assert want.items() <= fleet.titles(st).items() and not st["kept_aside"], st["messages"]
    assert not _asked(world.record_layout("Main"))


def test_a_question_reaches_everybody_and_so_does_the_answer(world, fleet_cache):
    """Two benches of this version give the same chart another title at the same time. The
    newer one is in force everywhere, a 1.4.6 included, both of them say once that the
    other one is kept, and the 1.4.6 hands the question on with what it writes itself. Who edits
    the title answers it, for everybody.

    A 1.4.0 drops the questions of a layout it opens. That counts as an answer, but both
    benches say so and keep the other value where it can be found. (They know it by the order
    of the channels, which a 1.4.0 drops as well.)"""
    _need(fleet_cache, "1.4.0", "1.4.6")
    routes = {"u/ch1": ["chart-1"], "u/ch2": ["chart-1"]}
    world.seed({"Main": {**SEED, "layout": {**CONTENT, "routes": routes},
                         "panel_order": {"chart-1": ["u/ch2", "u/ch1"]}}})
    a, b, d = (_start(world, n, v)[0] for n, v in (
        ("A", fleet.CURRENT), ("B", fleet.CURRENT), ("D", "1.4.6")))
    _meet(a, b, d)
    for x in (a, b, d):
        x.reopen()

    def ask(first, second, *others):
        _edit(a, chart_1=first)
        _edit(b, chart_1=second)            # b has not heard of it
        _meet(a, b, *others, sync=False)
        field = "layout/panels[chart-1]/title"
        for doc in (world.record_layout("Main"),
                    *(_file(x, "Main") for x in (a, b, *others))):
            assert _asked(doc) == {field: {first, second}}
            assert fleet.titles({"session": doc})["chart-1"] == second
        for x in (a, b):
            said = [m for m in x.state()["messages"] if any(t in m for t in TOLD)]
            assert len(said) == 1 and said[0].startswith(
                "Project “Shared bench”: 1 change meets a colleague's. One of the two counts "
                "now, the other one is kept. To choose: Project ▸ Changes to decide…"), (
                x.name, said)
        sent = len(world.hub.published())
        _meet(a, b, *others, sync=False)    # and that was that
        assert len(world.hub.published()) == sent

    ask("P of A", "P of B", d)
    st = d.reopen()
    assert fleet.titles(st)["chart-1"] == "P of B"
    assert not [m for m in st["messages"] if "decision" in m or "kept aside" in m]
    _edit(d, chart_3="Flow of D")
    _meet(a, b, d)
    assert all(map(_asked, (world.record_layout("Main"), world.remote_layout("Main"),
                            _file(a, "Main"))))
    assert _in_record(world)["chart-3"] == "Flow of D"
    a.reopen()
    _edit(a, chart_1="P for good")
    _meet(a, b, d)
    for doc in (world.record_layout("Main"), world.remote_layout("Main"),
                *(_file(x, "Main") for x in (a, b, d))):
        assert not _asked(doc)
        assert fleet.titles({"session": doc})["chart-1"] == "P for good"
    for x in (a, b):
        assert not [m for m in x.state()["messages"] if "closed" in m or "gone again" in m]

    d.quit()
    for x in (a, b):
        x.reopen()
    ask("P 2 of A", "P 2 of B")
    e, _ = _start(world, "E", "1.4.0")
    e.autosave()
    _edit(e, chart_5="Speed of E")
    _meet(a, b, e)
    assert not _asked(world.record_layout("Main"))
    got = _in_record(world)
    assert (got["chart-1"], got["chart-5"]) == ("P 2 of B", "Speed of E")
    for x in (a, b):
        assert any("has closed 1 open question" in m for m in x.state()["messages"]), x.name
        gone = x.py("import json\nresult = json.load(open(w._project_mgr.get(PID).path"
                    " + '.gone', encoding='utf-8'))")
        assert any("P 2 of A" in json.dumps(row) for row in gone), gone


def test_a_bench_comes_back_with_a_day_of_work(world, fleet_cache):
    """It was closed and started again without a link meanwhile. Colleagues of this version
    and of 1.4.6 have worked on. All of it is in the project then, on every bench, in the
    record and in the repository, once each."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED})
    a, b, c = (_start(world, n, v)[0] for n, v in (
        ("A", fleet.CURRENT), ("B", "1.4.6"), ("C", fleet.CURRENT)))
    _meet(a, b, c)
    for x in (a, b, c):
        x.reopen()
    a.offline()
    _edit(a, chart_2="T of A")
    _bookmark(a, "found by A")
    chart = a.add_panel(kind="chart", title="A's own")
    a.autosave()
    a.quit()
    a = world.bench("A", fleet.CURRENT)
    a.start(hub=False)
    a.switch()
    _edit(a, chart_5="S of A")
    assert not world.hub.published("A")
    _edit(b, chart_1="P of B")
    b.py("p = w._project_mgr.get(PID)\np.rename('Shared, by B')\nw._republish_if_hub(p)")
    _meet(b, c)
    c.reopen()
    _edit(c, chart_3="F of C")
    _bookmark(c, "found by C")
    _meet(b, c)
    a.attach()
    _meet(a, b, c)
    want = {"chart-1": "P of B", "chart-2": "T of A", "chart-3": "F of C", chart: "A's own",
            "chart-5": "S of A", "group-4": "Turbo", "numeric-6": "Current"}
    for doc in (world.record_layout("Main"), world.remote_layout("Main"),
                *(_file(x, "Main") for x in (a, b, c))):
        assert fleet.titles({"session": doc}) == want
        assert len(doc["layout"]["panels"]) == len(want) and not _asked(doc)
    assert sorted(_bookmarks(world)) == ["found by A", "found by C"]
    assert world.hub.record()["name"] == "Shared, by B"
    for x in (a, b, c):
        st = x.reopen()
        assert fleet.titles(st) == want, x.name
        assert x.py("p = w._project_mgr.get(PID)\nresult = [p.name, sorted("
                    "x['name'] for x in p.windows())]") == \
            ["Shared, by B", ["found by A", "found by C"]]


def test_back_to_1_4_6_with_work_no_hub_has_and_to_this_version_again(world, fleet_cache):
    """Bench A has an edit that never went up, and a question is open, when 1.4.6 is
    installed again. That one publishes the edit, works on, and knows nothing of our notes;
    so it leaves them, and this version finds them again when it is back. Nothing is lost,
    doubled or asked a second time."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED})
    a, b = (_start(world, n, fleet.CURRENT)[0] for n in "AB")
    _meet(a, b)
    a.reopen(), b.reopen()
    _edit(a, chart_1="P of A")
    _edit(b, chart_1="P of B")
    _meet(a, b)
    a.reopen(), b.reopen()
    a.offline()
    _edit(a, chart_2="T, unsent")
    a, st = _restart(world, a, "1.4.6")
    assert fleet.titles(st)["chart-2"] == "T, unsent"
    _meet(a, b)
    assert _in_record(world)["chart-2"] == "T, unsent"
    assert len(_asked(world.record_layout("Main"))) == 1
    a.offline()                             # (as 1.4.6 does it: the hub's list is gone)
    a.py("w._project_mgr.set_hub_offline()")
    _edit(a, chart_3="F, by 1.4.6")
    a, st = _restart(world, a, fleet.CURRENT)
    _meet(a, b)
    b.reopen()
    _edit(b, chart_5="S of B")
    _meet(a, b)
    want = {"chart-1": "P of B", "chart-2": "T, unsent", "chart-3": "F, by 1.4.6",
            "chart-5": "S of B", "group-4": "Turbo", "numeric-6": "Current"}
    for doc in (world.record_layout("Main"), world.remote_layout("Main"),
                *(_file(x, "Main") for x in (a, b))):
        assert fleet.titles({"session": doc}) == want
        assert len(doc["layout"]["panels"]) == len(want) and len(_asked(doc)) == 1
    said = [m for m in a.state()["all_messages"] if any(t in m for t in TOLD)]
    assert len(said) <= 1, said


@pytest.mark.parametrize("then", [fleet.CURRENT, "1.4.6"])
def test_killed_while_a_record_is_half_in_the_folder(world, fleet_cache, then):
    """The process is gone after the first of three files. The next start carries on before
    it reads the project. If a 1.4.6 starts instead, it replaces the project with the hub's
    record, as it does with every record; and this version, back again, does not put the
    rest of an old merge over what came since."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED, "Other": SEED})
    a, b = (_start(world, n, fleet.CURRENT)[0] for n in "AB")
    _meet(a, b)
    a.reopen(), b.reopen()
    a.offline()
    _edit(a, chart_2="T of A")
    for name in ("Main", "Other"):          # the colleague changes both, and the bookmarks
        b.open_layout(name=name)
        _edit(b, chart_1=f"P in {name}")
        b.deliver()
    _bookmark(b, "of B")
    b.deliver()
    assert a.py("""
import os, threading, time
real, done, stuck = os.replace, [], threading.Event()
def replace(src, dst):
    if os.sep + "taking-" in str(src):
        done.append(dst)
        if len(done) == 2:
            stuck.set()
            threading.Event().wait()        # for ever: the kill comes now
    return real(src, dst)
os.replace = replace
w._hub_records.linked(True)
w.hub._on_project_gui(bench.hub.record())
end = time.monotonic() + 30
while not stuck.is_set() and time.monotonic() < end:
    bench.app.processEvents()
result = [os.path.basename(f) for f in done]
""") == ["Main.json", "Other.json"]
    folder = a.py("result = w._project_mgr.get(PID).path")
    a.kill()
    assert os.path.exists(folder + ".taking")
    if then != fleet.CURRENT:
        a, _ = _start(world, "A", then)
        _meet(a, b)
        a.reopen()
        _edit(a, chart_3="F by 1.4.6")
        _meet(a, b)
        a.quit()
    a, st = _start(world, "A", fleet.CURRENT)
    assert not os.path.exists(folder + ".taking")
    _meet(a, b)
    for doc in (world.record_layout("Main"), world.remote_layout("Main"),
                *(_file(x, "Main") for x in (a, b))):
        got = fleet.titles({"session": doc})
        assert got["chart-1"] == "P in Main"
        if then == fleet.CURRENT:
            assert got["chart-2"] == "T of A"
        else:
            assert got["chart-3"] == "F by 1.4.6"
    assert fleet.titles({"session": _file(a, "Other")})["chart-1"] == "P in Other"
    assert _bookmarks(world) == ["of B"]


# -- git's merge (1.5.0, DESIGN §8.2 "Two commits become one") -----------------------------
LOG = "".join(f"line {i}\n" for i in range(1, 16))
KEYS = "sim-1/temp", "sim-2/flow"


def _write(bench, files):
    """Somebody writes these files with another program (None: deletes one), and only git
    brings them to the others."""
    bench.py(f"""
import os
for rel, text in {files!r}.items():
    path = os.path.join(w._project_mgr.get(PID).path, *rel.split("/"))
    if text is None:
        os.remove(path)
        continue
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
""")


def _lines(bench, **lines):
    """The user of ``bench`` changes lines of docs/log.md: ``line_2="..."``."""
    text = _files(bench)["docs/log.md"].splitlines()
    for line, new in lines.items():
        text[int(line.partition("_")[2]) - 1] = new
    _write(bench, {"docs/log.md": "\n".join(text) + "\n"})


def _files(bench):
    """{file: text} of the project's folder, as far as it is git's."""
    folder = bench.py("result = w._project_mgr.get(PID).path")
    names = subprocess.run(["git", "-C", folder, "ls-files", "-z"], capture_output=True,
                           text=True, encoding="utf-8", check=True).stdout.split("\0")
    out = {}
    for rel in filter(None, names):
        with open(os.path.join(folder, rel), encoding="utf-8", errors="replace") as fh:
            out[rel] = fh.read()
    return out


def _procedure(bench):
    """What the project's only procedure is set to, as this bench shows it."""
    return bench.py("[e] = w.procedures.entries()\n"
                    "result = {k: e[k] for k in ('id', 'name', 'params', 'heading')}")


def _head(world):
    return subprocess.run(["git", "-C", str(world.remote), "rev-parse", "main"],
                          capture_output=True, text=True, check=True).stdout.strip()


def _at_rest(world, *benches):
    """All have the same files, and when nobody edits, nobody has anything to merge or to
    publish any more. The files."""
    _meet(*benches)
    head, sent = _head(world), len(world.hub.published())
    for b in benches:
        _sync(b)
    assert not any([b.deliver() for b in benches])
    assert (_head(world), len(world.hub.published())) == (head, sent), "they go on merging"
    files = [_files(b) for b in benches]
    for b, got in zip(benches[1:], files[1:], strict=True):
        assert got == files[0], (b.name, [r for r in got.keys() | files[0].keys()
                                          if got.get(r) != files[0].get(r)])
    assert not [r for r, text in files[0].items() if "<<<<<<<" in text]
    return files[0]


def _copies_in(files):
    return {r: text for r, text in files.items() if r.startswith("conflicts/")}


def _colours(bench, colours):
    bench.py("from ferrodac.core import channelcolors\n"
             f"channelcolors.write(w._project_mgr.get(PID).path, {colours!r})")


@pytest.mark.parametrize("old", ["1.4.0", "1.4.6"])
def test_both_sides_change_the_same_files(world, fleet_cache, old):
    """A of this version and Z of a release change the same files before either has seen the
    other's: a layout, a document, the settings of a procedure, channel names and colours, and
    a file that one deletes. Whatever A merges has both in it, on every bench, also for B, who
    has done nothing. What Z merges by itself it merges as it always did, and that ends it: a
    line that it drops nobody of this version brings back again and again."""
    _need(fleet_cache, old)
    world.seed({"Main": SEED})
    a, b, z = (_start(world, n, v)[0] for n, v in (
        ("A", fleet.CURRENT), ("B", fleet.CURRENT), ("Z", old)))
    _meet(a, b, z)
    pid = a.py("result = w.procedures.add('pumpdown', trust=True)")
    _write(a, {"docs/log.md": LOG, "docs/plan.md": "the plan\n", "docs/old.md": "old\n",
               "data/run.csv": "0\n", "data/raw.csv": "0\n"})
    _colours(a, dict.fromkeys(KEYS, "#808080"))
    _at_rest(world, a, b, z)
    assert _procedure(z)["id"] == pid

    # 1. Z is first at the server, so A merges
    for x in (a, z):
        x.reopen()
    _edit(z, chart_1="P of Z")
    _lines(z, line_2="line 2 of Z")
    _write(z, {"docs/plan.md": None})
    z.py(f"w.procedures.update({pid!r}, name='Pump-down of Z')")
    z.py(f"w._project_mgr.get(PID).set_source_name({KEYS[0]!r}, 'Name of Z')")
    _edit(a, chart_2="T of A")
    _lines(a, line_9="line 9 of A")
    _write(a, {"docs/plan.md": "the plan, changed by A\n"})
    a.py(f"w.procedures.update({pid!r}, heading='Heading of A')")
    a.py(f"w._project_mgr.get(PID).set_source_name({KEYS[1]!r}, 'Name of A')")
    _colours(a, {KEYS[1]: "#0000aa"})
    if old != "1.4.0":                      # (which has no colours)
        _colours(z, {KEYS[0]: "#00aa00"})
    _sync(z)
    _sync(a)
    got = _at_rest(world, a, b, z)
    assert "line 2 of Z\n" in got["docs/log.md"] and "line 9 of A\n" in got["docs/log.md"]
    assert got["docs/plan.md"] == "the plan, changed by A\n"
    assert json.loads(got["source_names.json"])["names"] == dict(
        zip(KEYS, ("Name of Z", "Name of A"), strict=True))
    if old != "1.4.0":
        colours = json.loads(got["source_colors.json"])["colors"]
        assert (colours[KEYS[0]], colours[KEYS[1]]) == ("#00aa00", "#0000aa")
    for x in (a, b, z):
        shown = _procedure(x)
        assert (shown["name"], shown["heading"]) == ("Pump-down of Z", "Heading of A"), x.name
    now = _in_record(world)
    assert now["chart-1"] == "P of Z"       # (1.4.0 puts its whole screen over a layout)
    assert now["chart-2"] == "T of A" or old == "1.4.0"
    assert not _copies_in(got)

    # 2. The same line, the same table and the other way round with a deletion. A merges
    _lines(z, line_4="line 4 of Z")
    _write(z, {"data/run.csv": "of Z\n", "docs/old.md": "old, changed by Z\n"})
    _lines(a, line_4="line 4 of A", line_14="line 14 of A")
    _write(a, {"data/run.csv": "of A\n"})
    a.py("w._project_mgr.get(PID).delete_doc('old.md')")
    _sync(z)
    _sync(a)
    got = _at_rest(world, a, b, z)
    assert "line 4 of A\n" in got["docs/log.md"] and "line 14 of A\n" in got["docs/log.md"]
    assert got["data/run.csv"] == "of A\n" and got["docs/old.md"] == "old, changed by Z\n"
    copies = _copies_in(got)
    assert sorted(r.split(" (")[0] for r in copies) == ["conflicts/data/run",
                                                        "conflicts/docs/log"]
    assert any("line 4 of Z\n" in text for text in copies.values())
    assert "of Z\n" in copies.values()
    said = [m for m in a.state()["messages"] if "Both sides had changed" in m]
    assert len(said) == 1 and "docs/log.md" in said[0] and "data/run.csv" in said[0], said
    assert not [m for m in b.state()["messages"] if "conflicts/" in m]

    # 3. A is first, and Z merges by itself: line by line as git does it, and of the same line
    #    it keeps its own
    _lines(a, line_6="line 6 of A", line_12="line 12 of A")
    _lines(z, line_1="line 1 of Z", line_12="line 12 of Z")
    _sync(a)
    _sync(z)
    merged = _files(z)["docs/log.md"]
    assert "line 12 of Z\n" in merged and "line 1 of Z\n" in merged
    got = _at_rest(world, a, b, z)
    assert got["docs/log.md"] == merged and _copies_in(got) == copies


def test_nobody_merges_for_ever(world, fleet_cache):
    """Two benches of this version, a 1.4.6 and a 1.4.0 all change the same files, and sync in
    another order in every round, so that each has to merge what others have merged. When they
    stop editing they come to rest, with every line that a bench of this version has
    written."""
    _need(fleet_cache, "1.4.0", "1.4.6")
    world.seed({"Main": SEED})
    benches = [_start(world, n, v)[0] for n, v in (
        ("A", fleet.CURRENT), ("Y", "1.4.0"), ("B", fleet.CURRENT), ("Z", "1.4.6"))]
    _meet(*benches)
    _write(benches[0], {f"docs/{b.name}.md": LOG for b in benches} | {"docs/log.md": LOG})
    _at_rest(world, *benches)
    for n in range(4):
        for i, b in enumerate(benches):
            _write(b, {f"docs/{b.name}.md": _files(b)[f"docs/{b.name}.md"] + f"{b.name} {n}\n",
                       f"docs/{b.name}-{n}.md": f"{n}\n"})
            _lines(b, **{f"line_{1 + 4 * i}": f"{b.name} {n}"})
            b.rename(panel="chart-1", title=f"{b.name} {n}")    # all of them the same one
            b.autosave()
        for b in (*benches[n:], *benches[:n]):
            _sync(b)
    got = _at_rest(world, *benches)
    for i, b in enumerate(benches):
        assert got["docs/log.md"].splitlines()[4 * i] == f"{b.name} 3"
        assert got[f"docs/{b.name}.md"] == LOG + "".join(f"{b.name} {n}\n" for n in range(4))
        assert {f"docs/{b.name}-{n}.md" for n in range(4)} <= got.keys()
    assert not _copies_in(got)


@pytest.mark.parametrize("then", [fleet.CURRENT, "1.4.6"])
def test_killed_while_a_merge_is_half_in_the_folder(world, fleet_cache, then):
    """``kill -9`` after the first files of a merge. This version finishes it before it reads
    the project. A 1.4.6 that is started instead takes the files that are in for an edit of its
    own user, and merges what is missing by itself; then this version comes back. Nobody's work
    is gone, and nothing is there twice."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED})
    a, b = (_start(world, n, fleet.CURRENT)[0] for n in "AB")
    _write(a, {"docs/log.md": LOG, "docs/gone.md": "x\n"})
    _at_rest(world, a, b)
    theirs = {f"docs/b-{i}.md": f"{i}\n" for i in range(4)}
    _write(b, theirs)
    _lines(b, line_2="line 2 of B")
    b.py("w._project_mgr.get(PID).delete_doc('gone.md')")
    _colours(b, {KEYS[0]: "#00aa00"})
    _sync(b)
    _lines(a, line_9="line 9 of A")
    folder = a.py("""
import threading, time
from ferrodac.core.gitput import GitPut
stuck = threading.Event()
def probe(step):
    if step == "file docs/b-2.md":
        stuck.set()
        threading.Event().wait()            # for ever: the kill comes now
GitPut.probe = staticmethod(probe)
w._project_sync.sync(PID, "fleet")
end = time.monotonic() + 30
while not stuck.is_set() and time.monotonic() < end:
    bench.app.processEvents()
assert stuck.is_set()
result = w._project_mgr.get(PID).path
""")
    a.kill()
    journal = os.path.join(folder, ".git", "ferrodac", "merge.json")
    assert os.path.exists(journal)
    assert os.path.exists(os.path.join(folder, "docs", "b-1.md"))
    assert not os.path.exists(os.path.join(folder, "docs", "b-3.md"))
    a, st = _start(world, "A", then)
    if then != fleet.CURRENT:
        _sync(a)
        _lines(a, line_14="line 14 by 1.4.6")
        _meet(a, b)
        a, st = _restart(world, a, fleet.CURRENT)
    else:                                   # (the window has just come up)
        assert {r: t for r, t in _files(a).items() if r in theirs} == theirs
    assert not os.path.exists(journal)
    got = _at_rest(world, a, b)
    assert {r: got.get(r) for r in theirs} == theirs and "docs/gone.md" not in got
    text = got["docs/log.md"].splitlines()
    assert (text[1], text[8]) == ("line 2 of B", "line 9 of A") and len(text) == 15
    assert then == fleet.CURRENT or text[13] == "line 14 by 1.4.6"
    assert json.loads(got["source_colors.json"])["colors"][KEYS[0]] == "#00aa00"
    assert not _copies_in(got)
    for x in (a, b):
        said = [m for m in x.state()["all_messages"] if any(
            t in m for t in ("failed", "failing", "missing", "Both sides", "damaged"))]
        assert not said, (x.name, said)


def test_back_to_1_4_6_after_merges_and_to_this_version_again(world, fleet_cache):
    """The program on bench A goes back after it has merged: copies are in conflicts/, a
    question is open, its notes are in .git. 1.4.6 takes all that for ordinary files, works on
    and merges by itself. Then this version comes again, and the work of all three is there."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED, "Second": SEED})
    a, b = (_start(world, n, fleet.CURRENT)[0] for n in "AB")
    pid = a.py("result = w.procedures.add('pumpdown', trust=True)")
    _write(a, {"docs/log.md": LOG})
    _at_rest(world, a, b)
    for x in (a, b):                        # both: the same line, the same title
        x.reopen()
        _lines(x, line_4=f"line 4 of {x.name}")
        _edit(x, chart_1=f"P of {x.name}")
    a.py("p = w._project_mgr.get(PID)\np.delete_layout('Second')\nw._republish_if_hub(p)")
    _sync(b)
    _sync(a)
    before = _at_rest(world, a, b)
    copies = _copies_in(before)
    assert len(copies) == 1 and "layouts/Second.json" not in before
    question = _asked(world.record_layout("Main"))
    assert question == {"layout/panels[chart-1]/title": {"P of A", "P of B"}}

    a, st = _restart(world, a, "1.4.6")
    assert fleet.titles(st)["chart-1"] == _in_record(world)["chart-1"]
    _lines(a, line_9="line 9 by 1.4.6")
    a.py(f"w.procedures.update({pid!r}, name='Renamed by 1.4.6')")
    _edit(a, chart_2="T by 1.4.6")
    _lines(b, line_14="line 14 of B")
    _write(b, {"docs/new.md": "of B\n"})
    _sync(b)
    _sync(a)                                # merges as 1.4.6 does it
    _meet(a, b)
    _lines(b, line_1="line 1 of B")         # and here B merges what that one has made
    _lines(a, line_12="line 12 by 1.4.6")
    _sync(a)
    _sync(b)
    _at_rest(world, a, b)

    a, st = _restart(world, a, fleet.CURRENT)
    _lines(a, line_6="line 6 of A")
    _lines(b, line_10="line 10 of B")
    _sync(b)
    _sync(a)
    got = _at_rest(world, a, b)
    text = dict(enumerate(got["docs/log.md"].splitlines(), 1))
    assert len(text) == 15 and {n: t for n, t in text.items() if t != f"line {n}"} == {
        1: "line 1 of B", 4: before["docs/log.md"].splitlines()[3], 6: "line 6 of A",
        9: "line 9 by 1.4.6", 10: "line 10 of B", 12: "line 12 by 1.4.6", 14: "line 14 of B"}
    assert got["docs/new.md"] == "of B\n" and "layouts/Second.json" not in got
    assert _copies_in(got) == copies
    assert _procedure(b)["name"] == _procedure(a)["name"] == "Renamed by 1.4.6"
    assert _in_record(world)["chart-2"] == "T by 1.4.6"
    assert _asked(world.record_layout("Main")) == question


# -- the backup floor (§8.2) -----------------------------------------------------------
def test_1_4_6_opens_a_clone_again_that_this_version_backed_up(world, fleet_cache):
    """One machine: 1.4.6, this checkout, 1.4.6 again, this checkout again. Each release
    backs the clone up once, under its own name, and leaves the other's entry, tag and
    bundle alone: 1.4.6 finds its own as it wrote it. Then the way back that DESIGN §8.2
    ("How to go back") describes, step by step, on a machine that was off when a
    colleague published last: the project as it was before this version's first sync,
    opened by 1.4.6 and published again, to the colleague too."""
    _need(fleet_cache, "1.4.6")
    world.seed({"Main": SEED})
    a, _ = _start(world, "A", "1.4.6")
    a.rename(panel="chart-3", title="Flow (1.4.6)")
    a.autosave()
    _sync(a)
    repo = a.py("result = w._project_mgr.get(PID).path")
    data = os.path.join(a.dir, "data")

    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                              encoding="utf-8", check=True).stdout.split()

    def marks():
        with open(os.path.join(repo, ".git", "ferrodac", "backup.json"),
                  encoding="utf-8") as fh:
            return json.load(fh)

    def kept():
        return {sub: sorted(os.listdir(os.path.join(data, sub)))
                for sub in ("pre-1.4.1", "pre-1.5.0")
                if os.path.isdir(os.path.join(data, sub))}

    old, had = marks(), kept()
    assert list(old) == ["f1"] and list(had) == ["pre-1.4.1"], (old, had)

    a, _ = _restart(world, a, fleet.CURRENT)            # the upgrade
    _sync(a)
    entry = marks()["pre-1.5.0"]
    assert marks()["f1"] == old["f1"] and kept()["pre-1.4.1"] == had["pre-1.4.1"]
    assert set(git("tag", "-l")) >= {old["f1"]["tag"], entry["tag"]}
    assert os.path.isfile(entry["bundle"])
    assert os.path.isfile(os.path.join(entry["copies"], "working.json"))
    a.rename(panel="chart-3", title="Flow (1.5.0)")
    a.autosave()
    _sync(a)
    new, both = marks(), kept()

    a, st = _restart(world, a, "1.4.6")                 # only the program goes back
    assert fleet.titles(st)["chart-3"] == "Flow (1.5.0)"
    a.rename(panel="chart-2", title="Temperature (1.4.6)")
    a.autosave()
    _sync(a)
    assert (marks(), kept()) == (new, both)             # no second backup of its own
    assert fleet.titles({"session": world.remote_layout("Main")})["chart-2"] == \
        "Temperature (1.4.6)"

    a, _ = _restart(world, a, fleet.CURRENT)            # upgraded once more
    _sync(a)
    assert (marks(), kept()) == (new, both)
    a.quit()
    b, _ = _start(world, "B", fleet.CURRENT)
    _sync(b)
    b.rename(panel="chart-3", title="Flow (1.5.0, Ben)")
    b.autosave()
    _sync(b)

    def old_again(got):
        titles = fleet.titles({"session": got})
        return (titles["chart-2"], titles["chart-3"]) == ("Temperature", "Flow (1.4.6)")

    b.quit()                                            # steps 1 to 3: this machine takes
    a, st = _start(world, "A", fleet.CURRENT)           # in what it missed. Without that
    _sync(a)                                            # the hub's record would come at
    assert fleet.titles(st)["chart-3"] == "Flow (1.5.0, Ben)"     # 1.4.6's start, over
    a.quit()                                            # the restored layouts
    git("add", "-A")                                    # step 5 (nothing is pending)
    git("restore", f"--source={entry['tag']}", "--staged", "--worktree", ":/")
    shutil.copytree(entry["copies"], repo, dirs_exist_ok=True)              # step 6
    os.remove(os.path.join(repo, ".git", "ferrodac", "backup.json"))
    a, st = _start(world, "A", "1.4.6")                 # step 7
    assert old_again(st["session"])
    _sync(a)                                            # the files, for everybody
    assert old_again(_file(a, "Main")) and old_again(world.remote_layout("Main"))
    # The hub keeps the layouts a second time, in the project's record. This bench does
    # not take that one again, but one that is new to the project would, and publish it
    # over the files: until the next change here, which is why the instructions ask for
    # one at once.
    a, st = _restart(world, a)
    assert old_again(st["session"]) and old_again(_file(a, "Main"))
    assert not old_again(world.record_layout("Main"))
    a.rename(panel="chart-1", title="Pressure, back on 1.4.6")
    a.autosave()
    _sync(a)
    for got in (_file(a, "Main"), world.record_layout("Main"), world.remote_layout("Main")):
        assert old_again(got)
        assert fleet.titles({"session": got})["chart-1"] == "Pressure, back on 1.4.6"
    b, st = _start(world, "B", "1.4.6")                 # step 8
    _sync(b)
    for got in (st["session"], _file(b, "Main"), world.record_layout("Main"),
                world.remote_layout("Main")):
        assert old_again(got)
    b.quit()
    a, _ = _restart(world, a, fleet.CURRENT)            # and 1.5 installed once more: a new
    _sync(a)                                            # backup, with 1.4.6's work in it
    again = marks()["pre-1.5.0"]
    assert again["tag"] != entry["tag"] and os.path.isfile(entry["bundle"])
    main = json.loads(subprocess.run(
        ["git", "-C", repo, "show", f"{again['tag']}:layouts/Main.json"], check=True,
        capture_output=True, encoding="utf-8").stdout)
    assert old_again(main)
    assert fleet.titles({"session": main})["chart-1"] == "Pressure, back on 1.4.6"
