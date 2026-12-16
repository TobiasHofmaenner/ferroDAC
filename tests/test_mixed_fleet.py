"""A mixed fleet on one shared project (DESIGN §8.5.9, §8.5.11; PR 16).

Benches of 1.4.0 and 1.4.2 (the real released code, pinned by commit:
``tests/harness/fleet.py``) and of this checkout run in separate processes, each
with its own data root and settings, on one hub project whose files also travel by
git. They take turns: saves, publishes, git syncs, fresh opens, restarts, offline
edits, File ▸ Open, an upgrade and a rollback. Every test asserts that no
arrangement and no content is lost, and that no bench keeps copies aside or says a
colleague changed the layout when only an arrangement moved.

These tests are slow (each bench is a process that builds the real MainWindow) and
need the released sources, so they run only when asked for: ``-m fleet`` or
``FERRODAC_FLEET=1`` (``tests/conftest.py``). CI runs them in their own job, with
the release tags fetched. ``FERRODAC_FLEET_CURRENT=<tree>`` runs another build as
the new bench: with the 1.4.2 tree there, every test here fails.
"""

from __future__ import annotations

import json
import os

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


def _arrange(bench, group=True):
    """This bench's own arrangement, made with real mouse drags: the first chart
    narrower, the group box's first panel wider."""
    bench.drag(panel="chart-1", dx=-180)
    if group:
        bench.drag(panel="chart-5", dx=90, group="group-4")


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


@pytest.mark.parametrize("keyed", [True, False], ids=["shared-key", "no-key"])
@pytest.mark.parametrize("upgraded", [True, False], ids=["upgraded", "fresh"])
def test_a_142_and_a_143_bench_take_turns_on_one_layout(world, fleet_cache, keyed,
                                                        upgraded):
    """Ten rounds on one hub layout whose file also travels by git. The 1.4.2 bench
    B takes A's changes in (records, git), reopens (every third round: restarts),
    and its autosave rewrites the file with its own arrangement and without the key
    (bug b), which its git sync pushes; in rounds 2, 5 (offline) and 9 it also
    edits content, published. In rounds 3 and 8 a 1.4.2 bench that never had the
    project opens it fresh and syncs. The 1.4.3 bench A takes it all in, reopens
    (every third round: restarts) and edits content every round, once offline.

    A is upgraded from 1.4.2 (its own 1.4.2 arrangement is what it shows) or
    fresh. The layout either has a shared arrangement (A made it with File ▸ Add
    Layout, so its file has the key) or none (A's arrangement stays this bench's).

    Asserted every round: A's arrangement never changes (its intent, and what Qt
    shows); with a key, A's content write puts the key back into the file, the
    record and the repository, with Legacy blobs that hold that arrangement, and
    without one A never writes a key; every content edit reaches the other bench;
    each bench publishes once per content edit and never otherwise; A shows a
    notice only after B changed content, and no arrangement news line; a bench
    keeps a copy aside only by 1.4.2's content rule (``_Copies``)."""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    if upgraded:                                     # A ran 1.4.2 first, arranged
        a, st = _start(world, "A", "1.4.2")          # "Main" its own way, quit
        _arrange(a)
        a.autosave()
        _sync(a)
        shown_142 = fleet.shown(a.state())
        a.quit()
    b, _ = _start(world, "B", "1.4.2")
    b.autosave()
    _sync(b)
    a, st = _start(world, "A", fleet.CURRENT)
    if upgraded:                                     # the upgrade changes nothing on
        assert fleet.max_points(fleet.shown(st), shown_142) <= 1.0   # screen (G6),
        rec = st["store"]["layouts"]["Main"]         # lights no chip, names no
        assert rec.get("local") is None and rec["from"] == "blob"    # shared one
        assert not [m for m in st["messages"] if "with the arrangement" in m]
    a.deliver()
    _sync(a)
    st = a.reopen()
    name = "Main"
    if keyed:
        _arrange(a, group=not upgraded)
        name = "Bake-out"
        st = a.add_layout(name=name)
        _sync(a)
        key = _key_of(_file(a, name))
        assert key is not None and key["shared_by"] == "bench-A"
        b.deliver()
        b.open_layout(name=name)                    # B opens the new layout
        b.autosave()
        _sync(b)
    elif not upgraded:
        _arrange(a)                                  # A's own arrangement (local)
        st = a.state()
    intent0, shown0 = _intent(st), fleet.shown(st)
    assert st["layout"] == name
    titles = dict(fleet.titles(st))
    copies = {"A": _Copies("A"), "B": _Copies("B")}
    fresh = 0

    for i in range(1, 11):
        b_edits = i in (2, 5, 9)
        sent = {n: len(world.hub.published(n)) for n in ("A", "B")}
        # -- B (1.4.2): takes A's changes in, reopens, writes its own arrangement
        b.deliver()
        _sync(b)
        b, st_b = _restart(world, b) if i % 3 == 0 else (b, b.reopen())
        assert st_b["layout"] == name, (i, st_b["layout"])
        assert fleet.titles(st_b) == titles, (i, fleet.titles(st_b), titles)
        copies["B"].check(b, st_b, colleague_wrote=True, where=i)
        b.autosave()                                 # device activity: bug b
        if i in (4, 7):
            b.drag(panel="chart-2", dx=60)           # B rearranges its own screen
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
        if i == 7:
            a.offline()
        titles["chart-2"] = f"Temperature A{i}"
        a.rename(panel="chart-2", title=titles["chart-2"])
        a.autosave()
        copies["A"].wrote_content(titles)
        if i == 7:
            a.online()                               # the edit goes up at reconnect
        _sync(a)
        on_disk = _file(a, name)
        rec = world.record_layout(name)
        if keyed:
            assert _key_of(on_disk) == key, i
            assert _key_of(rec) == key, i
            assert _key_of(world.remote_layout(name)) == key, i
            assert _same(_blob_tree(on_disk, fleet.rows(st)), _key_tree(key)), i
        else:
            assert _key_of(on_disk) is None and _key_of(rec) is None, i
        assert {p["id"]: p["title"] for p in rec["layout"]["panels"]} == titles, i
        # one publish per content edit, on both sides: no restore, reopen, restart,
        # sync or arrangement write publishes (#20's guard, §8.5.4's restore)
        assert len(world.hub.published("A")) - sent["A"] == 1, i
        assert len(world.hub.published("B")) - sent["B"] == (1 if b_edits else 0), i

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
    the content as they were. Its next content write puts the key back."""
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
    assert _key_of(_file(a, "Bake-out")) == key
    assert _key_of(world.record_layout("Bake-out")) == key
    assert _key_of(world.remote_layout("Bake-out")) == key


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


def test_a_rollback_to_142_and_the_upgrade_back_lose_no_arrangement(world, fleet_cache):
    """One machine: 1.4.3, rolled back to 1.4.2, upgraded again (§8.5.4). 1.4.2 shows
    this bench's own arrangement of the open layout (from working.json), never
    touches the arrangement store, and drops the key of the file it rewrites.
    A drag made under 1.4.2 is what the upgrade back shows, as this bench's own
    (``local``); the shared arrangement is still the key's, the arrangement it
    replaced is kept as ``before``, and the next content write restores the key."""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    a, st, key = _keyed_layout(world)
    a.drag(panel="chart-2", dx=120)                 # this bench's own (local)
    assert a.wait_autosave()                        # the drag's save (1.5 s debounce)
    st = a.state()
    mine, titles = _intent(st), fleet.titles(st)
    store = st["store"]
    rec = store["layouts"]["Bake-out"]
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
    a.drag(panel="chart-1", dx=150)                 # a change made under 1.4.2
    a.autosave()
    st = a.state()
    under_142 = fleet.shown(st)
    a.quit()
    with open(store_path, "rb") as fh:
        assert fh.read() == store_bytes             # 1.4.2 never touches the store

    a, st = _start(world, "A", fleet.CURRENT)       # the upgrade back
    assert st["layout"] == "Bake-out" and fleet.titles(st) == titles
    assert _same(_intent(st), under_142, tol=0.5)
    rec = st["store"]["layouts"]["Bake-out"]
    assert _same(rec["local"], under_142, tol=0.5)
    assert _same(rec["shared"], _key_tree(key), tol=0.01)
    assert rec["before"]["why"] == "older version" and _same(rec["before"]["tree"], mine)
    a.rename(panel="chart-3", title="Flow (after the upgrade)")
    a.autosave()
    assert _key_of(_file(a, "Bake-out")) == key


def test_two_shares_and_competing_restores_converge_on_the_later_one(world, fleet_cache):
    """Two 1.4.3 benches each give the layout a shared arrangement (File ▸ Add
    Layout, replacing it: A's first, then C's, stamped later); a 1.4.2 bench drops
    the key. A, which has not reopened since its own, restores the earlier key with
    its next content write; C keeps its later one at its reopen (rule 1) and
    restores it with its own content write; at A's next reopen A shows C's. Both
    end on C's arrangement, and so do the record and the file."""
    _need(fleet_cache, "1.4.2")
    world.seed({"Main": SEED})
    a, st_a0, key_a = _keyed_layout(world)
    wrote = [fleet.titles(st_a0)]                   # every content A and C wrote
    c, st_c = _start(world, "C", fleet.CURRENT, open_project=False)
    c.deliver()
    c.switch()
    st_c = c.open_layout(name="Bake-out")
    assert _same(_intent(st_c), _key_tree(key_a), tol=0.01)
    c.drag(panel="chart-1", dx=200)
    c.drag(panel="chart-3", dx=-100)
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
    a.reopen()
    a.rename(panel="chart-3", title="Flow (A)")
    a.autosave()                                     # restores what A knows: A's
    _sync(a)
    wrote.append(fleet.titles(a.state()))
    assert _key_of(world.record_layout("Bake-out")) == key_a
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
    assert any("bench-C" in m and "with the arrangement" in m for m in st_a["messages"])
    a.rename(panel="chart-3", title="Flow (A again)")
    a.autosave()
    _sync(a)
    assert _key_of(world.record_layout("Bake-out")) == key_c
    assert _key_of(world.remote_layout("Bake-out")) == key_c
    for path in _kept_aside(world):                 # 1.4.2's content rule only: what
        with open(path, encoding="utf-8") as fh:    # a bench wrote itself and a
            held = {p["id"]: p["title"]               # colleague's later content
                    for p in json.load(fh)["layout"]["panels"]}   # replaced
        assert held in wrote, path
