"""Real app windows that share one hub project, in one process: what a screen shows, what its
file holds and what the hub has can be looked at between any two steps.

``Hub`` is the hub's project table in miniature: a publish is taken when its version is higher,
and waits at every bench until the test delivers it. ``Bench`` is one PC: its data folder, its
window, its records lane. Nothing is saved or delivered by itself, the test says when. Time
passes only in ``pump``.

Used by tests/test_layout_merging_save.py and by the simulation (tests/test_screens_fleet.py).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import types

from ferrodac.core.sharedstate import Side, classify, open_conflicts

PID = "f1ee7" + "0" * 27
SCHEMA = classify("layouts/x.json").schema


def chart(n, title=None, **state) -> dict:
    return {"id": f"chart-{n}", "kind": "chart", "title": title or f"t{n}", "state": state}


def layout_doc(panels, **more) -> dict:
    return {"version": 1, "devices": [], "layout": {
        "panels": panels, "detectors": [], "processors": [], "routes": {},
        "default_sink": panels[0]["id"] if panels else "", **more}, "dock": {}}


def record(layouts: dict) -> dict:
    return {"id": PID, "name": "Shared", "version": 1, "deleted": False, "sources": [],
            "windows": [], "layouts": {n: json.dumps(d, indent=2) for n, d in layouts.items()}}


def pump(qapp, secs=0.0, cond=None, timeout=20.0) -> bool:
    end = time.monotonic() + (timeout if cond else secs)
    while True:
        qapp.processEvents()
        if cond is not None and cond():
            return True
        if time.monotonic() >= end:
            return cond is None
        time.sleep(0.002)


class Hub:
    def __init__(self, layouts: dict):
        self.benches: list = []
        self.taken = 0                          # how many publishes it has taken
        self.record: dict = {"version": 0}
        self.publish(record(layouts))

    def publish(self, rec: dict) -> None:
        from ferrodac.net import convert
        rec = convert.project_from_proto(convert.project_to_proto(rec))
        if rec["version"] > self.record["version"]:
            self.record = rec
            self.taken += 1
            for b in self.benches:
                b.queue.append(rec)

    def colleague(self, change, name: str = "Main") -> None:
        """Somebody else's publish: ``change`` edits the layout ``name`` in place."""
        doc = json.loads(self.record["layouts"][name])
        change(doc)
        self.publish({**self.record, "version": self.record["version"] + 1, "layouts": {
            **self.record["layouts"], name: json.dumps(doc, indent=2)}})


class Bench:
    def __init__(self, qapp, make_window, hub: Hub, name: str, folder, *, clone: bool = True):
        """``clone``: the project has a repository here, so its records are merged."""
        self.qapp, self.make_window, self.hub, self.name = qapp, make_window, hub, name
        self.dir, self.queue, self.told = str(folder), [], []
        self.w = None
        self.start()
        self.w._switch_project(PID)
        self.idle()
        self.save()
        if clone:
            self.make_clone()

    # -- the app
    def start(self, online: bool = True) -> None:
        w = self.w = self.make_window(app_dir=self.dir)
        w._this_side = w._hub_records._me = lambda: Side(by=self.name, bench=self.name)
        w.statusBar().messageChanged.connect(lambda m: self.told.append(m) if m else None)
        w._autosave_timer.setInterval(10 ** 8)          # the test says when
        assert pump(self.qapp, cond=lambda: w._autosave_on)
        self.online = False
        if online:
            self.connect()

    def connect(self) -> None:
        w = self.w
        w.hub._viewer = types.SimpleNamespace(request_stop=lambda: None,
                                              join_worker=lambda timeout=None: True)

        def publish(rec, client=w.hub):
            if not rec or not self.online:
                return
            self.hub.publish(rec)
            client._project_sent[rec["id"]] = max(client._project_sent.get(rec["id"], 0),
                                                  int(rec["version"]))
        w.hub.publish_project = publish
        self.online = True
        if self not in self.hub.benches:
            self.hub.benches.append(self)
        w._hub_records.linked(True)
        self.queue[:] = [self.hub.record]
        self.deliver()

    def disconnect(self) -> None:
        self.online = False
        self.w._hub_records.linked(False)
        if self in self.hub.benches:
            self.hub.benches.remove(self)
        self.queue.clear()

    def stop(self, killed: bool = False) -> None:
        """The app is closed, or ``killed``: then nothing is saved any more."""
        self.disconnect()
        self.w._autosave_timer.stop()
        if killed:
            self.w._autosave_on = False
            self.w._do_autosave = lambda: None
        self.w.close()
        pump(self.qapp, 0.01)

    def restart(self, killed: bool = False) -> None:
        self.stop(killed)
        self.start()

    def make_clone(self) -> None:
        folder = self.project.path
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", self.name],
                     ["config", "user.email", f"{self.name}@bench.invalid"], ["add", "-A"],
                     ["commit", "-q", "--allow-empty", "-m", "Start"]):
            subprocess.run(["git", "-C", folder, *args], check=True)
        self.w._hub_records.synced(PID, [])
        self.connect()
        assert self.w._hub_records.merges(PID)

    def idle(self) -> None:
        """Until the records lane and git have nothing to do."""
        def busy() -> bool:
            r, now = self.w._hub_records, time.monotonic()
            return bool(r._running or r._backing_up or r._tell or self.w._git_ops.busy()
                        or any(r._may_run(p) for p in r._line)
                        or any(p.again is not None and p.again - now < 4
                               for p in r._projects.values())
                        or self.w._project_sync.in_flight(PID))
        calm = 0
        while calm < 2:
            assert pump(self.qapp, cond=lambda: not busy())
            pump(self.qapp, 0.004)
            calm = 0 if busy() else calm + 1

    def deliver(self, n: "int | None" = None) -> int:
        """The next ``n`` records arrive (None: all), one after the other."""
        k = 0
        while self.queue and (n is None or k < n):
            self.w.hub._on_project_gui(json.loads(json.dumps(self.queue.pop(0))))
            self.idle()
            k += 1
        return k

    def save(self) -> None:
        """What the autosave timer does."""
        self.w._autosave_timer.stop()
        self.w._do_autosave()
        self.w._autosave_timer.stop()
        self.idle()

    def reopen(self) -> None:
        other = next(q.id for q in self.w._project_mgr.projects() if q.id != PID)
        self.w._switch_project(other)
        self.w._switch_project(PID)
        self.save()                             # (the timer, if the open has started it)

    # -- the user
    @property
    def d(self):
        return self.w.dashboard

    def title(self, panel: str, text: str, save: bool = True) -> None:
        self.d.retitle_panel(self.d.panel(panel), text)
        self.d._emit_ports()
        if save:
            self.save()

    def delete(self, panel: str, save: bool = True) -> None:
        self.d.remove_panel(panel)
        if save:
            self.save()

    # -- what there is to see
    @property
    def project(self):
        return self.w._project_mgr.get(PID)

    def path(self, name: str = "Main") -> str:
        return self.project.layout_path(name)

    def raw(self, name: str = "Main") -> bytes:
        with open(self.path(name), "rb") as fh:
            return fh.read()

    def doc(self, name: str = "Main") -> dict:
        return json.loads(self.raw(name))

    def shown(self) -> dict:
        return {i: p.title for i, p in self.d._panels.items()}

    def filed(self, name: str = "Main") -> dict:
        return {p["id"]: p["title"] for p in self.doc(name)["layout"]["panels"]}

    def asked(self, name: str = "Main") -> dict:
        """{field: its values} of the open questions in the file."""
        return {m["field"].replace("layout/panels", ""): sorted(
            str(v.get("value", "deleted" if v.get("deleted") else "kept")) for v in m["values"])
            for m in open_conflicts(SCHEMA, self.doc(name))}

    def working(self) -> dict:
        with open(self.project.working_path, encoding="utf-8") as fh:
            return json.load(fh)

    def kept_aside(self) -> list:
        """The sessions that were kept beside the project."""
        out = []
        for folder in (os.path.dirname(self.project.path), os.path.join(self.dir, "kept")):
            if os.path.isdir(folder):
                out += [os.path.join(folder, f) for f in sorted(os.listdir(folder))
                        if ".working-" in f]
        return out


def meet(*benches: Bench) -> None:
    """Until nobody has anything new for anybody."""
    for _ in range(10):
        if not sum(b.deliver() for b in benches):
            return
    raise AssertionError("they publish at each other for ever")
