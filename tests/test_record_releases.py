"""Hub records between this version and the released ones, whose own code runs in the simulation
(tests/fleet/releases.py), and long hunts through random fleets. Opt-in: ``-m fleet``, about two
minutes on six cores."""

from __future__ import annotations

import json
import os

import pytest

from ferrodac.core import recordmerge as R
from tests.fleet import situations as T
from tests.fleet.contents import PID, open_marks, panel
from tests.fleet.sim import World, wire
from tests.harness import fleet as released
from tests.test_record_exchange import MAIN, add, change, questions, title, titles
from tests.test_recordstate import Pc

pytestmark = pytest.mark.fleet
CORES = min(6, os.cpu_count() or 1)


@pytest.fixture(autouse=True, scope="module")
def _sources():
    for version in ("1.4.0", "1.4.3", "1.4.6"):
        if why := released.available(version):
            pytest.skip(why)


# --- many seeds -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["busy", "outages"])
def test_next_to_released_versions(name):
    """A 1.4.x replaces files with what the hub has, so it loses edits: its own, and now and then
    one of ours. It must not be more than it loses among its own."""
    def lost(fleet, n):
        rows = T.many([(s, T.fleet(fleet), T.SITUATIONS[name]) for s in range(n)], CORES)
        total = T.total(rows)
        assert not total["endless"], T.why(rows)
        print(T.line(f"{name} {fleet}", rows))
        return (total["lost_new"] / max(1, total["edits_new"]),
                total["lost_old"] / max(1, total["edits_old"]))
    today = lost("0+3", 36)[1]
    for fleet, n in (("1+1", 36), ("2+1", 36), ("5+4+1", 12)):
        ours, theirs = lost(fleet, n)
        assert ours < .02 and theirs < today * 1.5, (fleet, ours, theirs, today)


def test_random_fleets_of_this_version():
    """Every trouble at once. What is lost has a reason that is known (``situations.worst``): a
    hub that was restored, a file that cannot be read, git as it is today."""
    jobs = [T.rough(s) for s in range(300)]
    rows = T.many(jobs, CORES)
    assert not [r["seed"] for r in rows if r["differ"] or r["endless"]], T.why(rows)
    plain = [r for (_s, _f, o), r in zip(jobs, rows, strict=True) if T.worst(o) == "none of these"]
    assert len(plain) > 50 and T.total(plain)["lost_new"] <= 1, T.why(plain)
    assert T.total(rows)["most_after_end"] < 50


def test_random_mixed_fleets():
    """It ends, and hardly ever does somebody have something else than the hub: then it is a
    1.4.x, which does not look at its files again."""
    jobs = [T.rough(s, mixed=True) for s in range(300)]
    rows = T.many(jobs, CORES)
    assert not [r["seed"] for r in rows if r["endless"]]
    ours = {r["seed"]: d for (_s, fleet, _o), r in zip(jobs, rows, strict=True)
            if (d := [b for b in r["why"]["differ"] if b[0] == "N"]) and "git" not in r["why"]["differ"]}
    assert not ours, T.why(rows)
    assert sum(r["differ"] for r in rows) <= 15


# --- case by case ----------------------------------------------------------------------------------------

@pytest.fixture
def fleet():
    worlds = []

    def make(*versions, **o):
        w = World(5, versions, **{"gap": 1, "crash": 0, "midedit": 0, **o})
        worlds.append(w)
        return w, *w.benches
    yield make
    for w in worlds:
        w.close()


def agree(w):
    return not any(R.news(b.get(), w.hub.rec) for b in w.benches)


def test_an_old_screen_of_1_4_6(fleet):
    w, a, b, z = fleet("1.5", "1.5", "1.4.6")
    screen = json.loads(z.get()[MAIN])
    title(a, 0, "from a")
    w.sim.wait(60)
    screen["layout"]["panels"][1]["title"] = "from an old screen"
    sent = w.count["sent"]
    z.put({**z.get(), MAIN: json.dumps(screen, indent=2).encode()})
    z.edited()
    w.sim.wait(600)
    assert titles(w)["bMain1"] == "tMain1" and titles(w)["bMain2"] == "from an old screen"
    assert w.count["sent"] == sent + 1 and agree(w)
    assert [u[2:] for u in a.undone] == [('"from a"', '"tMain1"')] and not b.undone


@pytest.mark.parametrize("n, period", [(2, 10), (5, 60)])
def test_a_1_4_0_that_knows_no_questions(fleet, n, period):
    """It writes its layout without them, again and again for two hours. Nobody answers it, and
    every bench of ours keeps both values for the user. (It knows the order of the channels as
    little, and that it is gone as well shows who has written the layout.)"""
    w, *benches, z = fleet(*["1.5"] * n, "1.4.0")
    change(z, lambda ps, doc: doc.update(panel_order={ps[0]["id"]: ["u/ch2", "u/ch1"]}))
    w.sim.wait(60)
    title(benches[0], 0, "from A")
    title(benches[1], 0, "from B")
    w.sim.wait(60)
    (question,) = questions(w)
    sent, saved, stop = w.count["sent"], 0, w.sim.now + 7200
    while w.sim.now < stop:
        change(z, lambda _ps, doc: [doc.pop(k, None) for k in ("_conflicts", "panel_order")],
               tell=False)
        z.app.republish()
        saved += 1
        w.sim.wait(period)
    w.sim.wait(4000)
    assert w.count["sent"] - sent <= saved and agree(w)
    for b in benches:
        assert any(sorted(x["value"] for x in m["values"]) == ["from A", "from B"] for _r, m in b.gone)
    assert question


def test_an_edit_by_1_4_6_beside_a_new_chart(fleet):
    w, a, z = fleet("1.5", "1.4.6")
    add(a, "bNew", "new")
    w.sim.wait(60)
    title(z, 0, "by 1.4.6")
    w.sim.wait(60)
    assert titles(w)["bNew"] == "new" and titles(w)["bMain1"] == "by 1.4.6" and agree(w)


# --- the same PC with another version ----------------------------------------------------------------------

class Old:
    """A released version on the folder of ``pc``, with a link to its hub."""

    def __init__(self, pc, root, version="1.4.6"):
        from tests.fleet.releases import Release
        self.pc, self.app = pc, Release(version, str(root), self.publish, lambda: None)
        assert self.app.path == pc.folder

    def publish(self, rec, *_a, **_k):
        if rec["version"] > self.pc.hub["version"]:
            self.pc.hub = wire(rec)

    def connect(self):
        self.app.link(True)
        self.app.deliver(self.pc.hub)


def edited(pc, text):
    pc.layout(lambda ps: ps[0].update(title=text))


def first_title(pc):
    return json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"][0]["title"]


@pytest.mark.parametrize("sent", [False, True])
def test_back_to_1_4_6_with_an_edit_that_is_not_up(tmp_path, sent):
    """The version in project.json is ahead of the note, so it publishes the edit. And after the
    next update the edit is there once."""
    pc = Pc(tmp_path)
    pc.start()
    if sent:                                # the answer never came, and the hub has not got it
        pc.records.link(True)
        pc.records.heard(pc.hub)
    pc.layout(lambda ps: ps.append(panel("chart-9", "bNew", "new")))
    edited(pc, "offline")
    pc.records.edited()
    assert bool(pc.records.work().send) == sent
    old = Old(pc, tmp_path)
    assert old.app.project.version == 6
    old.connect()
    assert pc.hub["version"] == 6 and first_title(pc) == "offline"
    old.app.deliver(pc.hub)
    pc.start()
    pc.connect()
    assert pc.hub["version"] == 6 and not R.news(pc.files(), pc.hub, True)
    assert not pc.notes() & {"sent", "taking", "offline"}


def test_an_edit_offline_in_1_4_6_then_the_update(tmp_path):
    pc = Pc(tmp_path)
    old = Old(pc, tmp_path)
    old.connect()
    old.app.link(False)
    edited(pc, "offline, 1.4.6")
    old.app.republish()
    assert pc.store.note("offline") is not None
    doc = json.loads(pc.hub["layouts"]["Main"])
    doc["layout"]["panels"][1]["title"] = "colleague"
    pc.hub = wire({**pc.hub, "version": 6, "layouts": {**pc.hub["layouts"], "Main": json.dumps(doc)}})
    pc.start()
    assert pc.records.own
    pc.connect()
    now = [p["title"] for p in json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"]]
    assert now[:2] == ["offline, 1.4.6", "colleague"] and not open_marks(pc.files())


def test_1_4_6_starts_beside_every_note_of_ours(tmp_path):
    """Also a journal, and one that is damaged."""
    pc = Pc(tmp_path)
    for kind in ("base", "sent", "taking", "mine", "gone"):
        with open(f"{pc.folder}.{kind}", "wb") as fh:
            fh.write(b'{"files": ')
    old = Old(pc, tmp_path)
    old.connect()
    assert old.app.project is not None and old.app.mgr.get(PID).version == 5
    assert pc.notes() == {"applied", "base", "sent", "taking", "mine", "gone"}
