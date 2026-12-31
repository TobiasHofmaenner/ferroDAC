"""Merged files in the hands of the released versions (``core/sharedstate``).

Real benches of 1.4.0, 1.4.2, 1.4.5 and of this checkout (tests/harness/fleet.py) make
the edits that tests/data/sharedstate has, and then read, show and save what the merge
made of them. Slow, and in need of the release tags: opt-in, like test_mixed_fleet.py
(``-m fleet`` or ``FERRODAC_FLEET=1``).
"""

from __future__ import annotations

import json
import os

import pytest
from sharedstate_files import ANNA, BOB, LAYOUTS, asked, file_of, items, merged

from ferrodac.core.sharedstate import merge_file
from ferrodac.core.sharedstate.ids import is_unique
from tests.harness import fleet
from tests.harness.sharedstate_fixtures import EMPTY, SAFE, content, edit, written_by

pytestmark = [pytest.mark.ui, pytest.mark.fleet]

VERSIONS = ("1.4.0", "1.4.2", "1.4.5", fleet.CURRENT)
PATH = "layouts/Rich.json"
#: messages that say a file could not be read, or was changed on purpose
TROUBLE = ("could not", "wrong shape", "kept aside", "saved aside", "problem", "corrupt")


@pytest.fixture(scope="session")
def fleet_cache(tmp_path_factory):
    return os.environ.get("FERRODAC_FLEET_CACHE") or str(tmp_path_factory.mktemp("fleet"))


@pytest.fixture
def world(tmp_path, fleet_cache):
    w = fleet.World(tmp_path / "world", cache=fleet_cache)
    yield w
    w.close()


def _need(cache, version):
    try:
        fleet.source(version, cache)
    except fleet.Unavailable as exc:
        if os.environ.get("FERRODAC_FLEET_REQUIRE") == "1":
            pytest.fail(str(exc))
        pytest.skip(str(exc))


def _layout(what, version, maker="1.4.6"):
    return written_by(LAYOUTS, maker, what, version)


def _open(world, version, docs):
    """A bench with these layouts in its project, and the first of them open."""
    world.seed({"Default": EMPTY, **docs}, git=False)
    b = world.bench("carol", version)
    b.py(SAFE + "\nresult = True")
    b.start(size=[1440, 900])
    b.switch()
    b.open_layout(name=next(iter(docs)))
    b.py("settle(1.0)\nresult = True")
    b.wait_autosave()
    b.autosave()
    return b


def _saved(bench, name="Rich"):
    with open(bench.py(f"result = bench.layout_path({name!r})"), "rb") as fh:
        return fh.read()


@pytest.mark.parametrize("version", VERSIONS)
def test_the_versions_write_what_the_golden_files_hold(world, fleet_cache, version):
    """Without the state of their window, which depends on the fonts of the machine."""
    _need(fleet_cache, version)
    like = "1.4.6" if version == fleet.CURRENT else version
    base = _layout("base", "1.4.6")
    for who in ("anna", "bob"):
        w = fleet.World(world.dir / who, cache=fleet_cache)
        try:
            opened, edited = edit(w, version, base, who)
        finally:
            w.close()
        golden = _layout(who, like)
        if version == fleet.CURRENT:
            edited, golden = _as_counted(edited, golden), _as_counted(golden, golden)
        assert content(edited) == content(golden), who
        if who == "bob":
            assert content(opened) == content(_layout("opened", like))


def _as_counted(data, like):
    """The layout ``data`` with the ids of ``like``, where 1.4.6 has counted the new items: this
    version makes ids that no other bench makes. (Routes are written in the order of the ids.)"""
    text, new = data.decode("utf-8"), 0
    mine, theirs = (json.loads(d)["layout"] for d in (data, like))
    for what in ("panels", "detectors", "processors"):
        for a, b in zip(mine[what], theirs[what], strict=True):
            if a["id"] != b["id"]:
                assert is_unique(a["id"]), a["id"]
                text, new = text.replace(a["id"], b["id"]), new + 1
    assert new or data is like, "nothing in it is new"
    doc = json.loads(text)
    doc["layout"]["routes"] = {k: sorted(v) for k, v in doc["layout"]["routes"].items()}
    return json.dumps(doc).encode()


@pytest.mark.parametrize("version", VERSIONS)
def test_every_version_shows_a_merged_layout_and_keeps_it(world, fleet_cache, version):
    _need(fleet_cache, version)
    # Both sides of 1.4.0: the window state in the file is Bob's, with his chart-17 in it,
    # which has a new id now. Then sides of two versions, on a layout with an arrangement.
    old = merged(_layout("base", "1.4.6", "1.4.0"), _layout("anna", "1.4.0", "1.4.0"),
                 _layout("bob", "1.4.0", "1.4.0"), relpath=PATH)
    new = merged(_layout("base", "1.4.6"), _layout("anna", "1.4.2"), _layout("bob", "1.4.6"),
                 relpath=PATH)
    b = _open(world, version, {"Rich": old, "New": new})
    for name, doc in (("Rich", old), ("New", new)):
        assert len(asked(doc)) == 3
        b.open_layout(name=name)
        b.py("settle(1.0)\nresult = True")
        state = b.state()
        assert state["layout"] == name
        assert fleet.titles(state) == {i: p["title"] for i, p in items(doc).items()}
        shown = state["session"]["layout"]
        for what in ("processors", "detectors", "routes"):
            assert _plain(shown[what]) == _plain(doc["layout"][what]), (name, what)
        assert not [m for m in state["all_messages"] if any(t in m.lower() for t in TROUBLE)]
        assert not state["kept_aside"]
        # Every panel has its place on the screen. The new id of Bob's chart stands in the
        # window state, too: up to 1.4.2 a panel it does not name is put at the side.
        tree = json.dumps(fleet.shown(state))
        assert all(f'"{i}"' in tree for i in items(doc))
    chart = next(i for i, p in items(old).items() if p["title"] == "Carbon dioxide")
    assert chart.startswith("chart-u") and ("panel::" + chart).encode("utf-16-be") in \
        _blob(old["dock"]["workspace"])

    # An edit on that bench: everything stays. A version that does not know the questions
    # drops them, which merges as an answer: the values in force stay.
    b.rename(panel="chart-16", title="Supply 2")
    b.autosave()
    after = json.loads(_saved(b, "New"))
    want = {i: p["title"] for i, p in items(new).items()} | {"chart-16": "Supply 2"}
    assert {i: p["title"] for i, p in items(after).items()} == want
    assert _plain(after["layout"]["routes"]) == _plain(new["layout"]["routes"])
    assert len(asked(after)) == (0 if version in ("1.4.0", "1.4.2") else 3)
    again = merge_file(PATH, *(json.dumps(d).encode() for d in (new, after, {
        **new, "later": 1})), (ANNA, BOB))
    assert {i: p["title"] for i, p in items(json.loads(again.data)).items()} == want


def _plain(value):
    """Without the order of a list or of an object."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return sorted(json.dumps(v, sort_keys=True) for v in value) if isinstance(value, list) \
        else value


def _blob(text):
    import base64
    return base64.b64decode(text)


@pytest.mark.parametrize("version", VERSIONS)
def test_every_version_reads_the_other_files_after_a_merge(world, fleet_cache, version, tmp_path):
    """With the version's own readers, from a project folder of merged files."""
    _need(fleet_cache, version)
    folder = tmp_path / "project"
    docs = {}
    for name in ("project.json", "sources.json", "source_names.json", "source_colors.json",
                 "procedures/instances.json"):
        got = merge_file(name, *(file_of("1.4.6", stage, name) for stage in (
            "rich", "edited", "cleared")), (ANNA, BOB))
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(got.data)
        docs[name] = json.loads(got.data)
        assert got.conflicts or name == "source_colors.json"
    b = world.bench("carol", version)
    b.py(SAFE + "\nresult = True")
    b.start()
    got = b.py(f"""
from ferrodac.core.projects import Project
p = Project({str(folder)!r})
result = {{"name": p.name, "description": p.description, "windows": p.windows(),
          "span": list(p.span), "keys": sorted(p.source_keys()), "names": p.source_names(),
          "record": p.to_record(), "procedures": w.procedures._read_entries(p)}}
try:
    from ferrodac.core import channelcolors
    result["colours"] = dict(channelcolors.read(p.path).colors)
except ImportError:                     # 1.4.0 to 1.4.2 have none
    result["colours"] = None
""")
    project = docs["project.json"]
    assert (got["name"], got["description"]) == (project["name"], project["description"])
    assert got["windows"] == project["favorites"]["windows"] == got["record"]["windows"]
    assert got["span"] == [project["span"]["t0"], project["span"]["t1"]]
    assert got["keys"] == sorted(c["key"] for c in docs["sources.json"]["sources"])
    assert got["names"] == docs["source_names.json"]["names"]
    assert got["procedures"] == docs["procedures/instances.json"]["instances"]
    assert got["colours"] in (None, docs["source_colors.json"]["colors"])
    assert not list(folder.glob("**/*.bad-*")), "read without a complaint"
