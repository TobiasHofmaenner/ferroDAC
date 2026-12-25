"""``core/recordstate``: hub records on the real disk. What is safe when the power goes, a disk
that refuses, files that cannot be replaced or read, notes that are damaged, names and paths
that lead somewhere else. Then whole exchanges between benches, on the same real store."""

from __future__ import annotations

import errno
import json
import os
import random
import re
import subprocess
import sys

import pytest

from ferrodac.core import recordmerge as R
from ferrodac.core import recordstate as S
from ferrodac.core.projectlock import LockTimeout, project_lock
from ferrodac.core.sharedstate import Side
from tests.fleet.contents import PID, T0, first_record, layout_doc, open_marks, panel
from tests.fleet.disk import Disk
from tests.fleet.sim import wire

MAIN, SECOND = "layouts/Main.json", "layouts/Second.json"


# --- one bench on a disk, and a hub --------------------------------------------------------------

class Pc:
    """The app on one PC, without the app: a hub cache with one project in it. ``hub`` is the
    hub's record; the answer to a publish comes at once."""

    def __init__(self, root, rec=None):
        self.hub = wire(rec or first_record())
        self.folder = os.path.join(str(root), "hub_projects", PID)
        os.makedirs(os.path.join(self.folder, ".git"))
        self.store = S.RecordStore(self.folder)
        self.store.backed_up = lambda: True
        self.write(R.documents(self.hub))
        # (as 1.4.x has noted it)
        self.store.write("applied", {"version": self.hub["version"], "at": T0,
                                     "record": self.hub})
        self.done, self.sent = [], lambda: None

    def write(self, files):
        for rel, raw in files.items():
            path = os.path.join(self.folder, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if raw is None:
                os.remove(path)
            else:
                with open(path, "wb") as fh:
                    fh.write(raw)

    def files(self):
        return self.store.read()

    def layout(self, change, rel=MAIN):
        """Somebody changes a layout: ``change(its panels)``."""
        doc = json.loads(self.files()[rel])
        change(doc["layout"]["panels"])
        self.write({rel: json.dumps(doc, indent=2).encode()})

    def start(self):
        self.now = T0
        self.records = S.ProjectRecords(
            self.store, Side(by="me", bench="here"), lambda: self.now, random.Random(1),
            lambda: self.now)
        return self.records

    def connect(self):
        self.records.link(True)
        self.records.heard(self.hub)
        self.settle()

    def settle(self):
        """Until nothing is left to do."""
        for _ in range(40):
            self.done.append(done := self.records.work())
            if done.send:
                self.sent()
                if done.send["version"] > self.hub["version"]:
                    self.hub = wire(done.send)
                self.records.heard(self.hub)
            elif done.again is None:
                return
            else:
                self.now = max(self.now, done.again)
        raise AssertionError("it does not end")

    def notes(self):
        return {n.rpartition(".")[2] for n in os.listdir(os.path.dirname(self.folder))
                if n.startswith(PID + ".")}


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path)


def by_colleague(rec, change=None, **more):
    """The next record of the hub: a colleague has changed something."""
    layouts = dict(rec["layouts"])
    if change:
        doc = json.loads(layouts["Main"])
        change(doc["layout"]["panels"])
        layouts["Main"] = json.dumps(doc, indent=2)
    return wire({**rec, "layouts": layouts, "version": rec["version"] + 1,
                 "modified": "2026-12-25T10:00:00+00:00", **more})


def titles(files, rel=MAIN):
    raw = files[rel] if rel in files else files["layouts"][rel[8:-5]]
    return {p["state"]["ylabel"]: p["title"] for p in json.loads(raw)["layout"]["panels"]}


# --- the power goes, or the disk refuses ------------------------------------------------------------

def both_changed(root):
    """A bench comes back with edits of its own, and the hub has a newer record. Everything
    a take-in does happens at once: a file that comes, one that goes, one that is merged with
    a question and a new id, one that cannot be read."""
    rec = first_record()
    rec["layouts"]["Damaged"] = rec["layouts"]["Second"]
    pc = Pc(root, rec)

    def ours(panels):
        panels[0]["title"] = "from here"
        panels.append(panel("chart-9", "bHere", "new here"))
    pc.layout(ours)
    pc.write({"sources.json": b'{"sources": [{"key": "s0"}, {"key": "s1"}, {"key": "s9"}]}',
              "layouts/Damaged.json": b'{"half',
              "source_names.json": b'{"names": {"s0": "Pressure"}}'})
    pc.store.write("offline", {"base": rec["version"], "at": T0})

    def theirs(panels):
        panels[0]["title"] = "from there"
        panels.append(panel("chart-9", "bThere", "new there"))
        del panels[2]
    layouts = json.loads(json.dumps(pc.hub["layouts"]))
    del layouts["Second"]
    layouts["New"] = json.dumps(layout_doc([panel("chart-1", "bNew", "t")]))
    layouts["Damaged"] = layouts["New"].replace("bNew", "bRepaired")
    pc.hub = by_colleague({**pc.hub, "layouts": layouts}, theirs, name="renamed there")
    return pc


def said(rec):
    """A record without what is another one each time."""
    docs = {rel: json.loads(raw) for rel, raw in R.documents(rec).items()}
    docs["project.json"].pop("version")
    return re.sub(r'"(at|ref)": [^,}]+', '"at": 0', json.dumps(docs, sort_keys=True))


def check_both_changed(pc):
    assert not R.news(pc.files(), pc.hub, True)
    t = titles(pc.hub)
    assert (t["bHere"], t["bThere"]) == ("new here", "new there") and "bMain3" not in t
    assert len(t) == 5
    (_rel, question), = open_marks(R.documents(pc.hub))
    assert "from here" in str(question) and "from there" in str(question)
    assert pc.hub["name"] == "renamed there"
    assert pc.hub["sources"] == ["s0", "s1", "s9"]
    assert sorted(pc.hub["layouts"]) == ["Damaged", "Main", "New"]
    assert "bRepaired" in pc.hub["layouts"]["Damaged"]
    aside = os.path.join(pc.folder, ".git", "ferrodac", "aside")
    kept = [os.path.join(aside, n) for n in os.listdir(aside) if not n.endswith(".tmp")]
    assert [open(path, "rb").read() for path in kept] == [b'{"half']
    assert not pc.notes() & {"taking", "sent", "offline"}
    assert not pc.records.busy


def test_the_same_comes_out_wherever_the_power_goes(tmp_path):
    """Before every step on the disk, and again before every step of what follows, as often
    as one likes: every state the disk can be left in is started from once. The hub may have
    our publish by then, or not."""
    pc = both_changed(tmp_path)
    result = None
    with Disk(tmp_path) as disk:
        todo, seen = [(dict(disk.safe), pc.hub)], set()
        cuts = 0

        def left(files, hub):
            nonlocal cuts
            cuts += 1
            key = json.dumps([hub["version"], hub["layouts"], sorted(
                (path, raw.decode()) for path, raw in files.items()
                if not path.endswith(".tmp") and os.path.join("ferrodac", "taking") not in path)])
            if key not in seen:
                seen.add(key)
                todo.append((files, hub))

        while todo:
            files, pc.hub = todo.pop()
            disk.before_step = lambda: None
            disk.power_back(files)
            disk.before_step = lambda: [left(f, pc.hub) for f in disk.outcomes()]
            pc.sent = disk.before_step      # the app is gone before the hub has it
            pc.start()
            pc.connect()
            check_both_changed(pc)
            result = result or said(pc.hub)
            assert said(pc.hub) == result
    print(cuts, len(seen))
    assert len(seen) > 30
