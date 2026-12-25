"""HubProjectSync — mirror local hub-project edits to a hub's Projects channel.

The exact same shape as HubTagSync (DESIGN §8.1): role-independent, watches the
hub's ``WatchProjects`` stream and hands incoming records to a callback (the Qt
glue materialises them into the client's ProjectManager cache); publishes local
creates/edits/deletes back up. Every published record is held in a pending set
and **re-published on every (re)connect**, so an edit made while the hub was down
still converges. The hub fans our own writes back to us, but the client merges
LWW by version, so there's no echo loop. grpc.aio in its own thread.

Unlike tags, projects are OPT-IN: only records the app explicitly publishes (an
"on hub" create, an edit to a hub project, a share-to-hub) ever flow here — the
app never auto-publishes its local projects.

The channel logic is the shared ``RecordSync`` (net/records.py, DESIGN §18.2);
this class only names the Projects RPCs and converters. Send failures are
reported like tags and samples (and the next reconnect replays them).
"""

from __future__ import annotations

import logging
from typing import Any

from ferrodac_contract.v1 import data_plane_pb2 as _pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as _rpc

from . import convert
from .records import REFUSED, RecordSync

log = logging.getLogger("hub.projects")
pb: Any = _pb                                  # generated without type stubs
rpc: Any = _rpc


def _publish(stub, wire):
    return stub.PublishProject(pb.PublishProjectRequest(project=wire))


def _delete(stub, wire):
    return stub.DeleteProject(pb.DeleteProjectRequest(
        id=wire.id, version=wire.version, origin_id=wire.origin_id))


async def _watch(stub):
    async for ev in stub.WatchProjects(pb.WatchProjectsRequest()):
        yield ev.project


class HubProjectSync(RecordSync):
    _thread_name = "hub-projects"
    _disconnect_label = "project sync"
    # Not part of "the same edit": the hub fills in git_remote (transparent dial),
    # and a hub that reloaded the project from its folder re-stamps modified —
    # neither makes a re-send of ours look like another bench's edit.
    _volatile_fields = ("git_remote", "modified", "created", "origin_id")

    def __init__(self, addr: str, agent_id: str = "ferrodac",
                 on_project=None, on_state=None, on_refused=None, merges=None):
        """``merges(project_id)``: whether the app merges what comes back for that project
        (ui/recordintake.py). Called on the thread of the link."""
        super().__init__(
            addr, agent_id=agent_id, stub_factory=rpc.ProjectsStub,
            publish_rpc=_publish, delete_rpc=_delete, watch_rpc=_watch,
            to_proto=convert.project_to_proto, from_proto=convert.project_from_proto,
            on_record=on_project,              # (record dict) — an incoming project
            on_state=on_state, report_as="project", logger=log,
            on_refused=on_refused)             # (key, message) — an edit not kept
        self._merges = merges or (lambda _pid: False)

    def _not_kept(self, ours: Any, theirs: Any, reason: str, detail: str,
                  live: bool = True) -> None:
        """Where the records are merged, one that came too late is not lost: the hub's is
        merged with it, and the result goes up. Only a refusal is still news."""
        if reason != REFUSED and self._merges(ours.id):
            log.info("project %s: the hub had another record when v%d came (%s); they are "
                     "merged", ours.id, int(ours.version), reason)
            return
        super()._not_kept(ours, theirs, reason, detail, live)
