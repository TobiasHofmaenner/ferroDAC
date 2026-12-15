"""HubTagSync — mirror the local TagStore to a hub's tag channel (DESIGN §7.3).

Role-independent: runs whenever connected to a hub, in either agent or viewer
mode (a pure viewer must be able to create tags too). Watches the hub's
``WatchTags`` stream and hands incoming tags to a callback (the Qt glue upserts
them into the local TagStore); publishes local creates/edits/deletes back up.

Reliability: every local tag is held in a pending set and **re-published on every
(re)connect**, so a tag created while the hub was down still converges — the same
self-healing trick the device agent uses for announcements. The hub fans our own
writes back to us, but the TagStore merges idempotently by version, so there is
no echo loop. Runs grpc.aio in its own thread; callbacks fire on that thread.

The channel logic is the shared ``RecordSync`` (net/records.py, DESIGN §18.2);
this class only names the Tags RPCs and converters.
"""

from __future__ import annotations

import logging
from typing import Any

from ferrodac_contract.v1 import data_plane_pb2 as _pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as _rpc

from . import convert
from .records import RecordSync

log = logging.getLogger("hub.tags")
pb: Any = _pb                                  # generated without type stubs
rpc: Any = _rpc


def _publish(stub, wire):
    return stub.PublishTag(pb.PublishTagRequest(tag=wire))


def _delete(stub, wire):
    return stub.DeleteTag(pb.DeleteTagRequest(
        id=wire.id, version=wire.version, origin_id=wire.origin_id))


async def _watch(stub):
    async for ev in stub.WatchTags(pb.WatchTagsRequest()):
        yield ev.tag


class HubTagSync(RecordSync):
    _thread_name = "hub-tags"
    _disconnect_label = "tag sync"
    _title_field = "label"                     # a tag is named by its label
    _reassert_taken = True                     # the hub keeps tag tombstones

    def __init__(self, addr: str, agent_id: str = "ferrodac",
                 on_tag=None, on_state=None, on_refused=None):
        super().__init__(
            addr, agent_id=agent_id, stub_factory=rpc.TagsStub,
            publish_rpc=_publish, delete_rpc=_delete, watch_rpc=_watch,
            to_proto=convert.tag_to_proto, from_proto=convert.tag_from_proto,
            on_record=on_tag,                  # (Marker) — an incoming tag/tombstone
            on_state=on_state, report_as="tag", logger=log,
            on_refused=on_refused)             # (key, message) — an edit not kept
