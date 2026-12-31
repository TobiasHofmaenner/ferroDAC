"""Clock, hub, links, benches, and the world they live in.

The hub follows ``server/hub/core.py`` ``publish_project``; a link follows ``RecordSync``: the
newest record of a project is pending until it is answered, it is sent again before the
snapshot of a new connection, a lost answer leaves it pending, and the hub sends every
accepted record to everybody, also to its author. Every record goes through the real wire
format, which leaves out what is empty.

    run(seed, fleet=("1.5", "1.4.6", …), **options) -> a dict of numbers
"""

from __future__ import annotations

import copy
import heapq
import itertools
import json
import os
import random
import shutil
import tempfile
from collections import Counter

from ferrodac.core import recordmerge as R
from ferrodac.core import recordstate as S
from ferrodac.core.sharedstate import Side, classify, dump
from ferrodac.net import convert

from . import gitmodel
from .contents import (
    PID,
    T0,
    charts,
    doc_of,
    first_record,
    iso,
    layout_doc,
    marks,
    open_marks,
    panel,
    slider,
    slots,
    tokens_of,
)
from .ledger import Ledger


class Sim:
    """The clock: what happens, in order of time."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.now, self.heap, self.n = T0, [], itertools.count()

    def after(self, dt, fn, *a):
        heapq.heappush(self.heap, (self.now + max(0.0, dt), next(self.n), fn, a))

    def step(self):
        self.now, _n, fn, a = heapq.heappop(self.heap)
        fn(*a)

    def run(self, until):
        while self.heap and self.heap[0][0] <= until:
            self.step()

    def wait(self, s):
        until = self.now + s
        self.run(until)
        self.now = until


# --- the hub ---------------------------------------------------------------------------------

def wire(rec: dict) -> dict:
    """A record as it comes out at the other end of the network."""
    pb = convert.project_to_proto(rec)
    return convert.project_from_proto(type(pb).FromString(pb.SerializeToString()))


class Hub:
    def __init__(self, sim, rec):
        self.sim, self.rec, self.links = sim, rec, []
        self.taken = self.refused = 0
        self.made = {rec["version"]: sim.now}       # when it took each of them
        self.refuse = False                 # takes nothing any more
        self.keep = lambda rec: None

    def publish(self, link, rec):
        cur = self.rec
        if rec["version"] <= cur["version"] or self.refuse:
            self.refused += 1
            return
        self.rec = {**rec, "git_remote": rec.get("git_remote") or cur.get("git_remote", "")}
        self.taken += 1
        self.made[rec["version"]] = self.sim.now
        self.keep(self.rec)
        for other in self.links:
            if other.up:
                other.send_down(self.rec)

    def again(self, back=None):
        """The hub starts again: it reads its records from the project folders. ``back``:
        from a backup, that record."""
        from ferrodac.core.projects import Project
        with tempfile.TemporaryDirectory(prefix="simhub-") as d:
            Project(d).apply_record(back or self.rec)
            self.rec = Project(d).to_record()
        for link in self.links:
            if link.up:
                link.drop()
                self.sim.after(self.sim.rng.uniform(3, 20), lambda k=link: k.up or k.connect())


class Link:
    """RecordSync and the network of one bench. ``lat``: the delay in s, from and to."""

    def __init__(self, sim, hub, bench, lat):
        self.sim, self.hub, self.bench, self.lat = sim, hub, bench, lat
        self.up, self.epoch, self.pending = False, 0, None
        self.down_at = self.up_at = 0.0
        hub.links.append(self)

    def _delay(self, attr):                 # in order: nothing overtakes on one link
        at = max(getattr(self, attr), self.sim.now + self.sim.rng.uniform(*self.lat))
        setattr(self, attr, at)
        return at - self.sim.now

    def connect(self):
        self.epoch += 1
        self.up = True
        self.bench.linked(True)
        if self.pending is not None:
            self._send(self.pending)
        self.sim.after(self._delay("up_at"), self._snapshot, self.epoch)

    def _snapshot(self, epoch):
        if epoch == self.epoch and self.up:
            self.send_down(self.hub.rec)

    def drop(self):
        self.epoch += 1
        self.up = False
        self.bench.linked(False)

    def publish(self, rec):
        self.pending = wire(rec)
        if self.up:
            self._send(self.pending)

    def _send(self, rec):
        self.sim.after(self._delay("up_at"), self._at_hub, rec, self.epoch)

    def _at_hub(self, rec, epoch):
        if epoch == self.epoch:
            self.hub.publish(self, rec)
            self.sim.after(self.sim.rng.uniform(*self.lat), self._ack, rec, epoch)

    def _ack(self, rec, epoch):
        if epoch == self.epoch and self.pending is rec:
            self.pending = None

    def send_down(self, rec):
        self.sim.after(self._delay("down_at"), self._arrive, wire(rec), self.epoch)

    def _arrive(self, rec, epoch):
        if epoch == self.epoch:
            self.bench.deliver(rec)

    def forget(self):                       # the app was closed: what is pending is gone
        self.pending = None


# --- a bench of this version -------------------------------------------------------------------

class PowerCut(BaseException):
    """The PC goes off. (Nothing may catch it on the way.)"""


class MemStore:
    """``RecordStore`` in memory. ``fuse``: this many more disk steps, then the power goes.
    ``held``: files another program holds open until then (Windows). ``before_put`` is called
    once, before files are replaced. tests/test_record_fleet.py holds it against the real
    store: the same fleet gives the same result on both."""

    def __init__(self, sim, files, notes):
        self.sim, self.files, self.notes, self.marked = sim, files, notes, None
        self.fuse, self.held, self.before_put = None, {}, None
        self.backup, self.moved, self.folder = False, 0, "a simulated folder"

    def _step(self):
        if self.fuse is not None:
            self.fuse -= 1
            if self.fuse < 0:
                self.fuse = None
                raise PowerCut

    def read(self):
        return dict(self.files)

    def layouts(self):
        return set(filter(R.is_layout, self.files))

    def can_have(self, _rel):
        return True

    def put(self, changes):
        if self.before_put:
            fn, self.before_put = self.before_put, None
            fn()
        got = S.Put()
        for rel in sorted(changes, key=lambda r: (
                r == R.PROJECT, not R.is_layout(r), changes[r][1] is not None, r)):
            was, new = changes[rel]
            now = self.files.get(rel)
            if now == new:
                continue
            if now != was:
                got.moved[rel] = now
                self.moved += 1
            elif self.held.get(rel, 0) > self.sim.now:
                got.held[rel] = f"{rel}: open"
            else:
                self._step()
                if new is None:
                    self.mark([rel])
                    del self.files[rel]
                else:
                    self.files[rel] = new
        return got

    def marks(self):
        return self.marked

    def mark(self, files):
        self.marked = (self.marked or set()).union(files)

    def keep(self, rel, data):
        return f"aside/{rel}"

    def note(self, kind):
        return self.notes.get(kind)

    def begin(self, job):
        self.write("taking", job)

    def write(self, kind, data):
        self._step()
        self.notes[kind] = copy.deepcopy(data)

    def drop(self, kind):
        if kind in self.notes:
            self._step()
            del self.notes[kind]

    def backed_up(self):
        return self.backup

    def power_back(self):
        """The PC starts again: here every step was on the disk at once."""


class Bench15:
    """``ProjectRecords`` and what the app will put around it: an inbox, one worker job at a
    time, timers."""
    version = "1.5"

    def __init__(self, world, name, rec, opts):
        self.w, self.sim, self.name, self.o = world, world.sim, name, opts
        files = R.documents(rec)
        doc = json.loads(files[R.PROJECT])
        files[R.PROJECT] = dump(classify(R.PROJECT), {
            **doc, "ferrodac_project": 1, "modified": rec["modified"], "filters": {}})
        # (as 1.4.x has written it: without the key "app")
        notes = {"applied": {"version": rec["version"], "record": wire(rec)}}
        if opts["disk"] is None:
            self.store = MemStore(self.sim, files, notes)
        else:
            from .disk import DiskStore
            self.store = DiskStore(self.sim, world.disk, os.path.join(opts["disk"], name, PID),
                                   files, notes)
        self.store.backup = opts["backup"] is None
        self.backup_at = None
        self.link, self.questions, self.gone, self.undone = None, {}, [], []
        self.crashes = self.gen = self.went_back = self.backups = self.deaf = 0
        self.start()

    def start(self):
        """The app starts: only what is on the disk is left."""
        self.records = S.ProjectRecords(
            self.store, Side(by=self.name, bench=self.name), lambda: self.sim.now,
            self.sim.rng, self.wall)
        self.inbox, self.busy, self.timer = [], False, None
        self.gen += 1

    def wall(self):
        """The PC's clock: hours wrong, and on one PC in three it jumps once."""
        h = self.o["skew"] * 3600
        if not h:
            return self.sim.now
        r = random.Random(f"{self.name}{self.w.seed}")
        off, jump = r.uniform(-h, h), r.uniform(-h, h) if r.random() < .3 else 0
        return self.sim.now + off + (jump if self.sim.now - T0 > 200 else 0)

    # -- the inbox, and the worker
    def _post(self, what, *a):
        self.inbox.append((what, a))
        self._run_lane()

    def _run_lane(self):
        if not self.busy:
            self.busy = True
            slow = any(what == "heard" for what, _ in self.inbox)
            self.sim.after(self.sim.rng.uniform(0.05, self.o["merge_time"]) if slow else
                           self.sim.rng.uniform(0.002, 0.03), self.lane, self.gen)

    def lane(self, gen):
        if gen != self.gen:
            return
        self._trouble()
        try:
            events, self.inbox = self.inbox, []
            for what, a in events:
                getattr(self.records, what)(*a)
            done = self.records.work()
        except PowerCut:
            self.crashes += 1
            self.busy = False
            self.store.power_back()
            self.w.restart(self)
            return
        finally:
            self.store.fuse = self.store.before_put = None
        self.busy = False
        self._look(self.store.files)
        self.gone += done.gone
        self.undone += done.undone
        self.went_back += done.went_back
        self.deaf = max(self.deaf, self.records.deaf)
        if done.backup and self.backup_at is None:
            self.backups += 1
            self.backup_at = self.sim.now
            self.sim.after(self.sim.rng.uniform(*self.o["backup"][:2]), self._backed_up, self.gen)
        if done.send:
            self.w.published(self)
            self.link.publish(done.send)
        if done.changed:
            self.w.changed(self, "record")
        if self.inbox:
            self._run_lane()
        elif done.again is not None and (self.timer is None or done.again < self.timer
                                         or self.timer <= self.sim.now):
            self.timer = done.again
            self.sim.after(done.again - self.sim.now + 0.001, self._tick, self.gen, done.again)

    def _trouble(self):
        rng, o = self.sim.rng, self.o
        if rng.random() < o["crash"]:
            self.store.fuse = rng.randrange(14)
        if rng.random() < o["midedit"] and self.w.started and \
                self.w.count["edits meanwhile"] < o["edits"] / 2 and self.sim.now < self.w.end:
            def meanwhile():
                self.w.count["edits meanwhile"] += 1
                self.w.edit(self)
            self.store.before_put = meanwhile
        if rng.random() < o["hold"]:
            self.store.held[rng.choice(sorted(self.store.files))] = self.sim.now + rng.uniform(1, 40)

    def _tick(self, gen, at):
        if gen == self.gen:
            if self.timer == at:
                self.timer = None
            self._run_lane()

    def _backed_up(self, gen):
        self.backup_at = None
        ok = self.sim.rng.random() >= self.o["backup"][2]
        self.store.backup = self.store.backup or ok
        if gen == self.gen:
            self._post("backed_up", ok)

    def _look(self, files):
        for rel, m in marks(files):
            self.questions.setdefault((rel, m["field"], tuple(sorted(tokens_of(m)))), m)

    # -- the link
    def linked(self, up):
        self._post("link", up)

    def deliver(self, rec):
        self._post("heard", rec)

    def restart(self):
        self.link.forget()
        self.backup_at = None
        self.start()

    # -- the user and git
    def get(self):
        return self.store.files

    def put(self, files):
        if self.o["crlf"] and int(self.name[1:]) % 2 == 0:
            files = {r: v.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n") for r, v in files.items()}
        if gone := self.store.files.keys() - files.keys():
            self.store.mark(gone)           # (as the app does, and git's merge)
        self.store.files = dict(files)

    def edited(self):
        self._post("edited")
        self.w.changed(self, "edit")

    def synced(self, files):
        """A git sync put ``files`` there."""
        self._look(files)
        self.gone += R.unanswered(self.store.files, files)
        was = self.store.files
        self.put(files)
        self._post("synced", [r for r in was.keys() | files.keys() if was.get(r) != files.get(r)])

    def api(self, kind, *a):
        """An edit of something that is not in a layout: read, change, write the file."""
        rel = R.SOURCES if kind.startswith("src") else R.PROJECT
        files = dict(self.store.files)
        doc = json.loads(files[rel])
        windows = doc.setdefault("favorites", {}).setdefault("windows", []) \
            if rel == R.PROJECT else []
        if kind == "name":
            doc["name"] = a[0]
        elif kind == "desc":
            doc["description"] = a[0]
        elif kind == "bm+":
            windows.append({"name": a[0], "t0": a[1], "t1": a[1] + 1})
        elif kind == "bm-":
            windows[:] = [w for w in windows if w["name"] != a[0]]
        else:
            keys = {x["key"] for x in doc["sources"]}
            keys = keys | {a[0]} if kind == "src+" else keys - {a[0]}
            doc["sources"] = [{"key": k} for k in sorted(keys)]
        files[rel] = dump(classify(rel), doc)
        self.store.files = files


class BenchOld:
    """A released version around ``releases.Release``."""

    def __init__(self, world, name, version, opts, folder):
        from .releases import Release
        self.w, self.sim, self.name, self.o, self.version = world, world.sim, name, opts, version
        self.link = None
        self.app = Release(version, folder, self._publish, lambda: world.changed(self, "offline"))
        self.screen = None                  # an open layout, as it was read when it was opened
        self.crashes = self.went_back = self.backups = self.deaf = 0
        self.questions: dict = {}

    def _publish(self, rec, *_a, **_k):
        self.w.published(self)
        self.link.publish({**rec, "modified": iso(self.sim.now)})

    def linked(self, up):
        self.app.link(up)

    def restart(self):
        self.link.forget()
        self.app.start()
        self.screen = None

    def deliver(self, rec):
        before = self.app.files()
        self.app.deliver(rec)
        if self.app.files() != before:
            self.w.changed(self, "record")

    def edited(self):
        self.app.republish()
        self.w.changed(self, "edit")

    def get(self):
        return self.app.files()

    def put(self, files):
        self.app.put(files)

    def synced(self, files):
        self.app.put(files)
        self.app.reread()

    def api(self, kind, *a):
        p = self.app.project
        if kind == "name":
            p.rename(a[0])
        elif kind == "desc":
            p.set_meta(description=a[0])
        elif kind == "bm+":
            p.add_window(a[0], a[1], a[1] + 1)
        elif kind == "bm-":
            p.remove_window(a[0])
        elif kind == "src+":
            p.set_sources(p.sources() + [{"key": a[0]}])
        else:
            p.set_sources([s for s in p.sources() if s["key"] != a[0]])


# --- the world -----------------------------------------------------------------------------------

#: Times in s, rates per s, the others as a share of all jobs of a bench.
OPTS = dict(
    edits=40, gap=20.0,                     # how many in all, and how far apart
    slide=0.0,                              # so many of them move a slider instead
    lat=(0.02, 0.4), merge_time=0.5,        # the network, and the longest merge
    drop=0.0, offline=(5.0, 300.0),         # a bench loses its link, for so long
    restart=0.0, crash=0.03,                # its app is started again; or the power goes
    midedit=0.05,                           # the user edits while a record is merged
    hold=0.0,                               # another program has a file open
    backup=None,                            # None: there is one; else (from, to, share failing)
    skew=0.0,                               # clocks wrong by up to so many hours
    broken=0,                               # so many layout files of each bench are damaged
    crlf=False, unknown=False,              # Windows line ends on some; keys nobody knows
    hub_restart=0, hub_back=0,              # it starts again; and from a backup
    refuse=False,                           # it takes nothing
    git=False, git_period=120.0,            # False, "146" as today, "library": a model
    line=False,                             # commits say which record they have: True, "exact"
    first=False,                            # a sync waits for the record of an own edit
    fe6=False,                              # an edit is a commit at once
    closed=None,                            # (open for, closed for): only an open one syncs
    stale=False, hot=False,                 # 1.4.x saves old screens; all work on one layout
    disk=None,                              # a folder: 1.5 benches have the real store in it
    fold=False,                             # and that one takes "main" for "Main"
    settle=7200.0)                          # how long it may take to end


class World:
    def __init__(self, seed, fleet, **opts):
        self.o = {**OPTS, **opts}
        gitmodel.ALL.clear()
        self.sim, self.seed, self.dir = Sim(seed), seed, None
        rec = first_record()
        self.started, self.slides, self.ids, self.end = False, [], None, float("inf")
        for n, text in rec["layouts"].items():
            d = json.loads(text)
            if self.o["slide"] and n == "Main":
                d["layout"]["panels"].append(slider(0))
            if self.o["unknown"]:           # what a later version might write
                d["later"] = {"x": [1, 2.0]}
                d["layout"]["panels"][0]["shade"] = "dark"
                d["layout"]["panels"][1]["state"]["later"] = 1
            rec["layouts"][n] = json.dumps(d, indent=2)
        self.hub = Hub(self.sim, rec)
        self.records = {rec["version"]: R.documents(rec)}
        self.hub.keep = lambda r: self.records.__setitem__(r["version"], R.documents(r))
        self.count: Counter = Counter()
        self.events: list = []
        self.benches: list = []
        self.disk = None
        if self.o["disk"] is not None:
            from .disk import Disk
            os.makedirs(self.o["disk"], exist_ok=True)
            self.o["disk"] = tempfile.mkdtemp(prefix=f"{seed}-", dir=self.o["disk"])
            self.disk = Disk(self.o["disk"], self.o["fold"]).__enter__()
        for i, v in enumerate(fleet):
            name = f"{'N' if v == '1.5' else 'S' if v == '1.4.6' else 'Z'}{i}"
            if v == "1.5":
                b = Bench15(self, name, rec, self.o)
            else:
                self.dir = self.dir or tempfile.mkdtemp(prefix="sim-")
                b = BenchOld(self, name, v, self.o, os.path.join(self.dir, name))
            b.link = Link(self.sim, self.hub, b, self.o["lat"])
            self.benches.append(b)
            b.link.connect()
        self.sim.run(self.sim.now + 30)
        self.ledger = Ledger(R.documents(rec))
        self.tok = itertools.count(1)
        self.last = self.last_edit = self.sim.now
        if self.o["git"]:
            self.origin = gitmodel.Commit(dict(self.benches[0].get()), (), self.sim.now, "o",
                                          "1.4.6", rec["version"] if self.o["line"] else None)
            for b in self.benches:
                b.put({**b.get(), **self.origin.tree} if b.version == "1.5" else self.origin.tree)
                b.head, b.touch, b.synced_at, b.waited = self.origin, None, float("-inf"), 0
                self.sim.after(self.sim.rng.uniform(0, self.o["git_period"]), self._period, b)
        self.spans: dict = {}
        if self.o["closed"]:
            self._open_and_close(*self.o["closed"])
        self.started = True
        self.hub.refuse = self.o["refuse"]

    def close(self):
        if self.disk:
            self.disk.__exit__()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def _open_and_close(self, on_s, off_s):
        """Each bench has the project open for a while and closed for longer."""
        r = random.Random(self.seed * 31 + 7)
        for b in self.benches:
            t, on, spans = self.sim.now, r.random() < on_s / (on_s + off_s), []
            while t < self.sim.now + self.o["edits"] * self.o["gap"] * 3:
                d = r.expovariate(1 / (on_s if on else off_s))
                if on:
                    spans.append((t, t + d))
                    self.sim.after(t - self.sim.now, self._sync, b)
                t, on = t + d, not on
            self.spans[b.name] = spans

    def isopen(self, b):
        return not self.o["closed"] or self.sim.now > self.end or any(
            a <= self.sim.now < e for a, e in self.spans[b.name])

    # -- what the benches report
    def published(self, b):
        self.count["sent"] += 1
        self.last = self.sim.now

    def changed(self, b, why):
        if self.o["git"] and hasattr(b, "touch"):
            if b.version == "1.5" and (why == "record" or self.o["fe6"]):
                self._commit(b)
            self._touch(b)

    def restart(self, b):
        b.restart()
        up = b.link.up
        b.link.drop()
        if up:
            self.sim.after(self.sim.rng.uniform(1, 20), self._reconnect, b)

    def _reconnect(self, b):
        if not b.link.up:
            b.link.connect()

    # -- git
    def _commit(self, b):
        tree = dict(b.get())
        if tree != b.head.tree:
            b.head = self._as_commit(b, tree, (b.head,))

    def _as_commit(self, b, tree, parents):
        if b.version != "1.5":
            return gitmodel.Commit(tree, parents, self.sim.now, b.name, b.version)
        note, exact = b.records.note, False
        n = note["version"] if self.o["line"] else None
        if n and (len(parents) > 1 or self.o["line"] == "exact"):
            exact = not R.news(tree, note, True)
            if len(parents) > 1 and not exact:      # (as ProjectRepo.record_line)
                n = max(c.record or 0 for c in parents) or None
        return gitmodel.Commit(tree, parents, self.sim.now, b.name, "1.5.0", n,
                               exact and self.o["line"] == "exact")

    def _touch(self, b):
        if b.touch is None:
            b.touch = self.sim.now + max(5.0, b.synced_at + 30.0 - self.sim.now)
            self.sim.after(b.touch - self.sim.now, self._sync, b)

    def _period(self, b):
        self._sync(b)
        if self.sim.now < self.end + 1500:
            self.sim.after(self.o["git_period"], self._period, b)

    def _sync(self, b):
        b.touch = None
        if not b.link.up or not self.isopen(b):
            return
        if b.version == "1.5" and b.records.busy:
            self.sim.after(5.0, self._touch, b)
            return
        if b.version == "1.5" and self.o["first"] and b.records.own and b.waited < 10:
            b.waited += 1                   # the record of an own edit first, git after it
            b.touch = self.sim.now + 1.0
            self.sim.after(1.0, self._sync, b)
            return
        b.waited = 0
        b.synced_at = self.sim.now
        self._commit(b)
        theirs = self.origin
        if not b.head.has(theirs):
            if theirs.has(b.head):
                b.head = theirs
            else:
                if b.version == "1.5" and self.o["git"] == "library":
                    tree = gitmodel.merge_by_library(
                        b.head, theirs, b.records.older, self.hub.made).files
                else:
                    base = gitmodel.merge_base(b.head, theirs)
                    tree = gitmodel.merge_146(base.tree, b.head.tree, theirs.tree)
                b.head = self._as_commit(b, tree, (b.head, theirs))
            if b.head.tree != b.get():
                b.synced(b.head.tree)
        self.origin = b.head

    # -- edits
    KINDS = (("name", 1), ("desc", 1), ("bm+", 2), ("bm-", 1), ("src+", 2), ("src-", 1),
             ("title", 8), ("panel+", 3), ("panel-", 1), ("lay+", 1), ("lay-", .5))

    def edit(self, b):
        """Somebody at bench ``b`` does something."""
        rng, kinds = self.sim.rng, self.KINDS
        if self.o["closed"]:                # where it is open; one in ten: a rename from the
            there = [x for x in self.benches if self.isopen(x)]     # navigator, closed
            if there and rng.random() >= 0.1:
                b = b if b in there else rng.choice(there)
            else:
                kinds = (("name", 1), ("desc", 1))
        if self.o["slide"] and rng.random() < self.o["slide"]:
            return self.slide(b)
        kind = rng.choices([k for k, _ in kinds], [w for _, w in kinds])[0]
        if b.version != "1.5" and b.app.project is None:
            return                          # 1.4.0 lists no hub project without a link
        files = b.get()
        have, _twice = slots(files)
        token = f"T{next(self.tok)}"
        if kind in ("name", "desc", "bm+", "src+", "bm-", "src-"):
            did = self._edit_meta(b, kind, files, have, token)
        else:
            did = self._edit_layout(b, kind, files, have, token)
        if did:
            self.count["edits"] += 1
            self.events.append((round(self.sim.now - T0, 1), b.name, kind, token))
            self.last_edit = self.sim.now
            b.edited()

    def _saw(self, files, have, slot):
        """What somebody with these files in front of him knows about a slot."""
        out = [have[slot]] if slot in have else []
        for _rel, m in marks(files):
            tokens = [json.loads(t) for t in tokens_of(m) if t[0] == '"']
            if any(t in tokens for t in out):
                out += tokens
        return out

    def _edit_meta(self, b, kind, files, have, token):
        rng, led, now = self.sim.rng, self.ledger, self.sim.now
        if kind in ("name", "desc"):
            led.answer(files, (kind,))
            led.edit((kind,), self._saw(files, have, (kind,)), token, b.name, now)
            b.api(kind, token)
        elif kind.endswith("+"):
            led.edit((kind[:-1], token), (), token, b.name, now)
            b.api(kind, token, float(rng.randrange(1000)))
        else:
            pick = sorted(s for s in have if s[0] == kind[:-1])
            if len(pick) < 2:
                return False
            s = rng.choice(pick)
            led.answer(files, s)
            led.edit(s, self._saw(files, have, s), "DEL" + token, b.name, now)
            b.api(kind, s[1])
        return True

    def _edit_layout(self, b, kind, files, have, token):
        rng, led, now = self.sim.rng, self.ledger, self.sim.now
        lays = sorted(s[1] for s in have if s[0] == "lay")
        if not lays:
            return False
        name = rng.choice(lays[:1] if self.o["hot"] else lays)
        rel, files, dead = f"layouts/{name}.json", dict(files), "DEL" + token
        if kind == "lay+":
            led.edit(("lay", token), (), token, b.name, now)
            led.sees[(("panel", token, "b" + token), "b" + token)] = set()
            led.sees[(("title", token, "b" + token), "t" + token)] = set()
            files[f"layouts/{token}.json"] = json.dumps(
                layout_doc([panel("chart-1", "b" + token, "t" + token)]), indent=2).encode()
            b.put(files)
            return True
        if kind == "lay-":
            if len(lays) < 2:
                return False
            for s in have:
                if s[0] in ("lay", "panel") and s[1] == name:
                    led.answer(files, s)
            led.edit(("lay", name), self._saw(files, have, ("lay", name)), dead, b.name, now)
            for s, was, *_ in led.ops:      # what was deleted in it before
                if s[0] == "panel" and s[1] == name and was[:3] == "DEL" and s not in have:
                    led.at.setdefault((s, dead), set()).add(was)
            for s in have:
                if s[0] in ("panel", "title") and s[1] == name:
                    led.at.setdefault((s, dead), set()).update(
                        led.known(s, self._saw(files, have, s)))
            del files[rel]
            b.put(files)
            return True
        doc, old_screen = json.loads(files[rel]), False
        if self.o["stale"] and b.version != "1.5":
            # The layout is open here: what is saved is the screen, as it was read when it
            # was opened, with this bench's own edits.
            if b.screen is None or b.screen[0] != rel or rng.random() < 0.1:
                b.screen = [rel, doc]
            doc, old_screen = b.screen[1], True
            have = slots({rel: json.dumps(doc).encode()})[0]
        panels = doc["layout"]["panels"]
        if kind == "panel+":
            n = 1 + max([int(p["id"].split("-")[1]) for p in panels
                         if p["id"].count("-") == 1 and p["id"].split("-")[1].isdigit()] or [0])
            s = ("panel", name, "b" + token)
            led.answer(files, s)
            led.edit(s, (), "b" + token, b.name, now)
            led.sees[(("title", *s[1:]), "t" + token)] = set()
            panels.append(panel(f"chart-{n}", "b" + token, "t" + token))
        elif not charts(doc):
            return False
        else:
            p = rng.choice(charts(doc))
            birth = p["state"]["ylabel"]
            s = ("title" if kind == "title" else "panel", name, birth)
            if not old_screen:
                led.answer(files, s)
            if kind == "title":
                led.edit(s, [p["title"]] if old_screen else self._saw(files, have, s),
                         token, b.name, now)
                p["title"] = token
            else:
                t = ("title", name, birth)
                led.edit(s, [birth], dead, b.name, now)
                led.at.setdefault((t, dead), set()).update(
                    led.known(t, self._saw(files, have, t)))
                panels.remove(p)
        files[rel] = json.dumps(doc, indent=2).encode()
        b.put(files)
        return True

    def slide(self, b):
        """Somebody moves the slider: nothing that is ever asked about; the last one counts."""
        files, rel = dict(b.get()), "layouts/Main.json"
        doc = doc_of(files, rel)
        for p in doc["layout"]["panels"] if doc else ():
            if p["id"] == "slider-1":
                p["state"]["pos"] = n = 1 + len(self.slides)
                self.slides.append(n)
                files[rel] = json.dumps(doc, indent=2).encode()
                b.put(files)
                self.last_edit = self.sim.now
                b.edited()

    # -- the run
    def go(self):
        rng, o, t = self.sim.rng, self.o, 0.0
        for _ in range(o["edits"]):
            t += rng.expovariate(1.0 / o["gap"])
            self.sim.after(t, self.edit, rng.choice(self.benches))
        self.end = self.sim.now + t
        for b in self.benches:
            for what, does in (("drop", self._outage), ("restart", self.restart)):
                s = 0.0
                while o[what]:
                    s += rng.expovariate(o[what])
                    if s >= t:
                        break
                    self.sim.after(s, does, b)
            for _ in range(o["broken"]):
                self.sim.after(rng.uniform(0, t), self.damage, b)
        for _ in range(o["hub_restart"]):
            self.sim.after(rng.uniform(0, t), self.hub.again)
        for _ in range(o["hub_back"]):
            at, kept = rng.uniform(t / 4, t), []
            self.sim.after(at - t / 8, lambda k=kept: k.append(self.hub.rec))
            self.sim.after(at, lambda k=kept: self.hub.again(k[0]))
        self.last = self.last_edit = self.sim.now
        self.sim.run(self.end)
        sent = self.count["sent"]
        for b in self.benches:              # everybody comes back
            if not b.link.up:
                self.sim.after(rng.uniform(1, 60), self._reconnect, b)
        self.sim.run(self.end + o["settle"])
        return self.judge(sent)

    def damage(self, b):
        """A layout file of this bench cannot be read any more."""
        files = dict(b.get())
        rels = sorted(filter(R.is_layout, files))
        if rels:
            rel = self.sim.rng.choice(rels)
            files[rel] = files[rel][:len(files[rel]) // 2]
            b.put(files)

    def _outage(self, b):
        if b.link.up:
            b.link.drop()
            self.sim.after(self.sim.rng.uniform(*self.o["offline"]), self._reconnect, b)

    def judge(self, sent_at_end=0):
        """What became of the edits. Counted strictly: one counts as asked only if its
        question is still open at the end, or somebody answered it while seeing it."""
        hub, new = R.documents(self.hub.rec), [b for b in self.benches if b.version == "1.5"]
        differ = {b.name: d for b in self.benches if (d := R.news(b.get(), self.hub.rec))}
        there = [m for b in self.benches for m in open_marks(b.get())]
        view = hub
        if self.o["git"]:
            if d := R.news(self.origin.tree, self.hub.rec):
                differ["git"] = d
            there += open_marks(self.origin.tree)
            final = (new or self.benches)[0].get()      # a record has no questions of these
            view = {**hub, **{r: final[r] for r in (R.PROJECT, R.SOURCES) if r in final}}
        lost, asked, twice = self.ledger.judge(view, there)
        # told: a 1.5 bench has said that the question went away, and keeps what it asked
        gone = [m for b in new for m in b.gone]
        untold = [x for x in self.ledger.judge(view, there + gone)[0] if not self.in_list(*x[:3])]
        questions = {k: m for b in self.benches for k, m in b.questions.items()}
        version = {b.name: b.version for b in self.benches}

        def of(rows, name, is_new):
            return sum((version[x[name]] == "1.5") == is_new for x in rows)
        return dict(
            edits=self.count["edits"], sent=self.count["sent"], taken=self.hub.taken,
            refused=self.hub.refused, after_end=self.count["sent"] - sent_at_end,
            settle=round(self.last - self.last_edit, 1),
            endless=int(bool(self.sim.heap)),   # something still waits to happen
            lost_new=of(lost, 2, True), lost_old=of(lost, 2, False),
            edits_new=of(self.events, 1, True), edits_old=of(self.events, 1, False),
            untold_new=of(untold, 2, True), asked=len(asked), questions=len(questions),
            false=sum(self.ledger.false_question(k[2]) for k in questions),
            twice=len({x[:3] for x in twice if x[0] == "panel"}),
            gone=len({json.dumps(m, sort_keys=True) for _rel, m in gone}),
            undone=sum(len(b.undone) for b in new), differ=int(bool(differ)),
            crashes=sum(b.crashes for b in self.benches),
            went_back=sum(b.went_back for b in new), backups=sum(b.backups for b in new),
            deaf=max((b.deaf for b in new), default=0),
            moved=sum(getattr(b.store, "moved", 0) for b in new),
            slid=self._slid(), slides=int(bool(self.slides)),
            why={"lost": lost, "untold": untold, "twice": twice, "differ": differ})

    def in_list(self, slot, token, bench):
        """The bench that made this edit has noted that a record put it back."""
        if self.ids is None:                # the chart born as "bT15": its id, in any record
            self.ids = {}
            for docs in self.records.values():
                for rel in filter(R.is_layout, docs):
                    for p in charts(doc_of(docs, rel) or {"layout": {"panels": []}}):
                        self.ids.setdefault((rel[8:-5], p["state"]["ylabel"]), set()).add(p["id"])
        text = json.dumps(token)
        for rel, path, value, _now in getattr(next(
                b for b in self.benches if b.name == bench), "undone", ()):
            if slot[0] in ("panel", "title") and rel == f"layouts/{slot[1]}.json":
                if any(i in str(path[2:3]) for i in self.ids.get(slot[1:], ())) and (
                        slot[0] == "panel" and len(path) == 3 or value == text
                        or slot[0] == "title" and len(path) == 3 and value is not None):
                    return True             # (a title goes with its chart)
            elif slot[0] == "lay" and rel == f"layouts/{slot[1]}.json" and not path:
                return True
            elif not rel.startswith("layouts/") and token.strip("DEL") and (
                    slot[-1] in str(path) if slot[0] in ("bm", "src") else value == text):
                return True
        return False

    def _slid(self):
        """1: every bench and the hub have the slider where it was put last."""
        def pos(files):
            doc = doc_of(files, "layouts/Main.json")
            return next((p["state"]["pos"] for p in doc["layout"]["panels"]
                         if p["id"] == "slider-1"), None) if doc else None
        got = {pos(R.documents(self.hub.rec)), *(pos(b.get()) for b in self.benches)}
        return int(bool(self.slides) and got == {self.slides[-1]})


def run(seed, fleet, **opts) -> dict:
    w = World(seed, fleet, **opts)
    try:
        return w.go()
    finally:
        w.close()
