"""The project channel of a hub, for app windows in the same process.

``ProjectsHub`` is the hub's own project table (server/hub/core.py) behind a real gRPC
server, so a window talks to it over its real link: ``connect(w)``. Everything else a hub has
hangs, as in ``hanging_hub``. A test can hold back the hub's answers, slip in a colleague's
record just before one of ours, and end every connection.

Import with ``from projects_hub import ...`` (pytest puts tests/ on sys.path).
"""

from __future__ import annotations

import os
import queue
import threading
import time

from ferrodac_contract.v1 import data_plane_pb2 as pb
from hanging_hub import HangingHub

from ferrodac.net.convert import project_from_proto, project_to_proto


class ProjectsHub:
    def __init__(self, folder):
        from hub.core import Hub
        self.table = Hub(projects_dir=os.path.join(str(folder), "projects"))
        self._lock = threading.RLock()
        self._links: list = []              # one queue per connected window
        self.came: list = []                # every publish: (record, whether it was taken)
        self.before = None                  # called with a publish before it is judged
        self.open = threading.Event()       # cleared: publishes wait at the door
        self.open.set()
        self._net = HangingHub()
        self._net.answer("Projects/PublishProject", self._publish)
        self._net.answer("Projects/WatchProjects", self._watch)
        self._net.start()

    def stop(self) -> None:
        self.open.set()
        self.cut(for_good=True)
        self._net.stop()

    # -- the service (server/hub/service.py, without Gitea)
    def _publish(self, request):
        self.open.wait(10.0)
        before, self.before = self.before, None
        if before is not None:
            before(project_from_proto(request.project))
        taken = self._put(request.project)
        self.came.append((project_from_proto(request.project), taken))
        return pb.ProjectAck(ok=True, detail="" if taken else "stale/duplicate")

    def _put(self, wire) -> bool:
        with self._lock:
            taken = self.table.publish_project(wire)
            if taken:
                for q in self._links:
                    q.put(wire)
            return taken

    def _watch(self, _request):
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._links.append(q)
            for wire in self.table.project_snapshot():
                q.put(wire)
        while (wire := q.get()) is not None:
            yield pb.ProjectEvent(type=pb.ProjectEvent.UPDATED, project=wire)

    # -- what a test does
    def cut(self, for_good: bool = False) -> None:
        """Every connection ends; the windows come back by themselves (after 2 s)."""
        with self._lock:
            links, self._links = self._links, []
        for q in links:
            q.put(None)

    def record(self, pid: str) -> "dict | None":
        wire = next((p for p in self.table.project_snapshot() if p.id == pid), None)
        return None if wire is None else project_from_proto(wire)

    def colleague(self, pid: str, change=None, **more) -> dict:
        """The next record, by a colleague who has seen the last one: ``change(record)``."""
        rec = {**self.record(pid), "modified": "2026-12-25T10:00:00+00:00", **more}
        rec["version"] += 1
        if change is not None:
            change(rec)
        assert self._put(project_to_proto(rec))
        return rec

    def new(self, rec: dict) -> dict:
        assert self._put(project_to_proto(rec))
        return self.record(rec["id"])

    def delete(self, pid: str) -> None:
        self._put(pb.Project(id=pid, version=self.record(pid)["version"] + 1, deleted=True))

    def connect(self, w) -> None:
        w.hub.connect_to_hub(self._net.addr, as_agent=False, as_viewer=False)


def pump(qapp, cond, timeout: float = 15.0) -> bool:
    """The event loop until ``cond()`` holds."""
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            return False
        qapp.processEvents()
        time.sleep(0.005)
    return True
