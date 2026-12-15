"""HubSampleSync — mirror the local SampleStore to a hub's Samples channel (§18.2).

Samples are shaped like tags: role-independent, auto-published (the app pushes its
whole catalog, tombstones included, on every connect), held in a pending set and
re-published on every (re)connect, merged LWW by version on both sides. Watches the
hub's ``WatchSamples`` stream (snapshot, then live) and hands each incoming Sample
to a callback on the worker thread (the Qt glue re-posts it to the GUI thread and
merges it with ``SampleStore.upsert``, which never re-publishes it).

The channel logic is the shared ``RecordSync`` (net/records.py).
"""

from __future__ import annotations

import logging
from typing import Any

from ferrodac_contract.v1 import data_plane_pb2 as _pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as _rpc

from . import convert
from .records import RecordSync

log = logging.getLogger("hub.samples")
pb: Any = _pb                                  # generated without type stubs
rpc: Any = _rpc


def _publish(stub, wire):
    """PublishSample — for live records AND tombstones. A sample tombstone travels
    as the full record (parents, fields, description) so the hub stores exactly
    what the deleting machine stored; DeleteSample carries only id/version/origin
    and would leave the hub to rebuild the record (and a hub that never saw the
    live sample could not). The lineage of the deleted sample's descendants
    depends on its parents surviving the delete (§18.2)."""
    return stub.PublishSample(pb.PublishSampleRequest(sample=wire))


async def _watch(stub):
    async for ev in stub.WatchSamples(pb.WatchSamplesRequest()):
        yield ev.sample


class HubSampleSync(RecordSync):
    _thread_name = "hub-samples"
    _disconnect_label = "sample sync"
    _reassert_taken = True                     # the hub keeps sample tombstones

    def __init__(self, addr: str, agent_id: str = "ferrodac",
                 on_sample=None, on_state=None, on_refused=None):
        super().__init__(
            addr, agent_id=agent_id, stub_factory=rpc.SamplesStub,
            publish_rpc=_publish, delete_rpc=_publish, watch_rpc=_watch,
            to_proto=convert.sample_to_proto, from_proto=convert.sample_from_proto,
            on_record=on_sample,               # (Sample) — an incoming sample/tombstone
            on_state=on_state, report_as="sample", logger=log,
            on_refused=on_refused)             # (key, message) — an edit not kept
