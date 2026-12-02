"""gRPC servicers: the two roles from the contract.

Ingest (agent → hub): one bidirectional Session per agent.
Viewer (client → hub): catalog snapshot/watch + live subscribe.

Auth is the reserved seam: the `token` on Hello/requests is accepted
unconditionally here (allow-all). Enforcement later becomes a metadata
interceptor — no servicer change.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid as _uuid
from typing import Any

import grpc

from ferrodac.core.errors import report
from ferrodac.core.videostore import DISK_FLOOR_GB, seg_key
from ferrodac.core.wirecheck import check_remote_url, is_safe_id
from ferrodac_contract.v1 import data_plane_pb2 as pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

from .core import (CONTRACT_VERSION, HUB_VERSION, RELIABLE_WATCH_MAX, DocMember, Hub,
                   Subscriber)

log = logging.getLogger("hub")
_pb: Any = pb                     # the generated modules have no stubs (new code uses
_rpc: Any = rpc                   # these aliases, so the pyright ratchet stays flat)


async def _end_on_overflow(context) -> None:
    """A reliable watch queue overflowed (core._offer_reliable left its None sentinel):
    end the stream with RESOURCE_EXHAUSTED. The client's reconnect loop dials again and
    resyncs from the snapshot. With no context (a direct call) the caller just returns."""
    if context is not None:
        await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                            "watch backlog overflow — reconnect to resync")


class IngestServicer(rpc.IngestServicer):
    """Agents dial out and hold one Session open. Up: hello/announce/readings/
    retire/heartbeat. Down: welcome now, commands later (reserved)."""

    def __init__(self, hub: Hub):
        self.hub = hub

    async def Session(self, request_iterator, context):  # noqa: N802
        mine: set[str] = set()          # devices this session announced
        agent = "?"
        # Down channel: a queue-driven push stream (the Docs-session template) so
        # the hub can send unsolicited HubMessages (frame demand, §9) — the
        # request iterator is consumed by a side task instead of the generator.
        outq: asyncio.Queue = asyncio.Queue(maxsize=64)
        done = asyncio.Event()

        async def reader():
            nonlocal agent
            try:
                async for msg in request_iterator:
                    which = msg.WhichOneof("msg")
                    if which == "hello":
                        agent = msg.hello.agent_id or "?"
                        cv = msg.hello.contract_version
                        if cv and cv != CONTRACT_VERSION:   # soft check — log only
                            log.warning(
                                "agent %s speaks contract v%s, hub is v%s — "
                                "proceeding; mismatched fields may be ignored",
                                agent, cv, CONTRACT_VERSION)
                        log.info("agent connected: %s", agent)
                        self.hub.register_agent_session(agent, outq)   # agent-id routing
                        outq.put_nowait(pb.HubMessage(welcome=pb.Welcome(
                            session_id=_uuid.uuid4().hex,
                            contract_version=CONTRACT_VERSION,
                            hub_version=HUB_VERSION)))
                    elif which == "announce":
                        self.hub.announce(msg.announce)
                        mine.add(msg.announce.uuid)
                        self.hub.register_agent((msg.announce.uuid, outq))
                        log.info("announce: %s (%s) from %s",
                                 msg.announce.name, msg.announce.uuid, agent)
                    elif which == "readings":
                        self.hub.publish(msg.readings)
                    elif which == "retire":     # no-op if a newer session owns it
                        self.hub.release_device(msg.retire.device_uuid, outq)
                        mine.discard(msg.retire.device_uuid)
                    elif which == "ack":
                        self.hub.deliver_ack(msg.ack)   # control: command result (§5.3)
                    elif which == "prompt":             # interaction §7.3: opened / closed
                        ev = msg.prompt
                        sub = ev.WhichOneof("ev")
                        if sub == "opened":
                            self.hub.prompt_opened(ev.opened, outq)
                        elif sub == "closed":
                            self.hub.prompt_closed(ev.closed)
                    elif which == "heartbeat":
                        pass
            finally:
                done.set()

        task = asyncio.ensure_future(reader())
        fin = asyncio.ensure_future(done.wait())    # once: the agent stream ended
        get = None
        try:
            while True:
                get = asyncio.ensure_future(outq.get())
                await asyncio.wait({get, fin}, return_when=asyncio.FIRST_COMPLETED)
                if not get.done():
                    break                       # agent stream ended
                down, get = get.result(), None
                yield down
        finally:
            # cancelled (stream gone) or ended: leave no orphaned per-session task
            for fut in (get, fin, task):
                if fut is not None and not fut.done():
                    fut.cancel()
            self.hub.unregister_agent_session(agent, outq)   # drop the agent-id route
            self.hub.close_prompts_for(outq)   # its open prompts vanish (viewers withdraw)
            # session ended ⇒ its devices vanish, except those another session has
            # re-announced since (a reconnect: it owns their route now)
            released = sum(self.hub.release_device(u, outq) for u in mine)
            log.info("agent disconnected: %s (retired %d of %d device(s))",
                     agent, released, len(mine))


class ViewerServicer(rpc.ViewerServicer):
    def __init__(self, hub: Hub):
        self.hub = hub

    async def GetInfo(self, request, context):  # noqa: N802
        return pb.HubInfo(hub_version=HUB_VERSION,
                          contract_version=CONTRACT_VERSION)

    async def GetCatalog(self, request, context):  # noqa: N802
        return pb.Catalog(devices=self.hub.snapshot())

    async def SendCommand(self, request, context):  # noqa: N802
        """Control plane (§5.3): set a sink on a device the hub knows. Routes to the
        owning agent and relays its Ack; ok=false if no agent owns it or it failed."""
        return await self.hub.send_command(request)

    async def SetConfig(self, request, context):  # noqa: N802
        """Control plane (§5.3): configure a device (option/rate/name) the hub knows."""
        return await self.hub.send_config(request)

    async def AddRemoteDevice(self, request, context):  # noqa: N802
        """Ask a client (by agent_id) to onboard one of its available devices."""
        return await self.hub.add_device(request)

    async def RemoveRemoteDevice(self, request, context):  # noqa: N802
        """Ask the owning client (by device uuid) to retire an active device — the
        reverse of AddRemoteDevice."""
        return await self.hub.remove_device(request)

    async def WatchPrompts(self, request, context):  # noqa: N802
        """Interaction §7.3: OPEN device prompts — snapshot of open, then live opens/closes.
        Register BEFORE snapshotting so nothing is missed in the gap (a dup is an
        idempotent add-by-id in the viewer's store)."""
        # BOUNDED, and an overflow IS lossy: _offer_reliable discards the backlog ('closed'
        # events included) and the stream ends with RESOURCE_EXHAUSTED. The reconnect
        # snapshot re-sends only OPEN prompts (no tombstones), and neither HubPromptWatch
        # nor the viewer inbox withdraws a card missing from it, so a close lost this way
        # leaves a stale card until someone answers it (the hub then replies "no such open
        # prompt"). Known client-side gap, out of scope for HY-7.
        q: asyncio.Queue = asyncio.Queue(maxsize=RELIABLE_WATCH_MAX)
        self.hub.add_prompt_watcher(q)
        try:
            for wire in self.hub.open_prompts():
                yield pb.PromptEvent(opened=wire)
            while True:
                event = await q.get()
                if event is None:            # overflow sentinel → end; re-snapshot is OPEN-only
                    await _end_on_overflow(context)
                    return
                yield event
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_prompt_watcher(q)

    async def RespondPrompt(self, request, context):  # noqa: N802
        """Interaction §7.3: answer an open prompt → routed to the owning agent, which
        resolves it locally + drives the device (first-responder-wins)."""
        return self.hub.respond_prompt(request)

    async def WatchCatalog(self, request, context):  # noqa: N802
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        # register BEFORE snapshotting so nothing is missed in the gap; a device
        # caught in both shows up as a duplicate ADDED, which viewers treat as an
        # idempotent upsert by uuid.
        self.hub.add_watcher(q)
        try:
            for desc in self.hub.snapshot():
                yield pb.CatalogEvent(type=pb.CatalogEvent.ADDED, device=desc)
            while True:
                yield await q.get()
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_watcher(q)

    async def Subscribe(self, request, context):  # noqa: N802
        refs = None
        if request.sources:
            refs = {(s.device_uuid, s.source_id) for s in request.sources}
        sub = Subscriber(refs)
        self.hub.add_subscriber(sub)
        try:
            while True:
                yield await sub.queue.get()
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_subscriber(sub)

    async def WatchFrames(self, request, context):  # noqa: N802
        """Live video for EXPLICIT refs only (§9): opening the stream is the
        demand signal — the hub tells the owning agent to start encoding while
        >=1 watcher holds the ref. Small queue = latest-wins conflation."""
        if not request.sources:             # a catch-all frame watch is refused:
            return                          # it would demand-start EVERY camera
        refs = {(s.device_uuid, s.source_id) for s in request.sources}
        sub = Subscriber(refs)
        sub.queue = asyncio.Queue(maxsize=4)   # frames: drop-oldest ≈ latest-wins
        self.hub.add_frame_watcher(sub)
        try:
            while True:
                yield await sub.queue.get()
        except asyncio.CancelledError:
            pass
        finally:
            self.hub.remove_frame_watcher(sub)


class TagsServicer(rpc.TagsServicer):
    """Tags — role-independent (any client may publish/delete/watch). Tags ride
    their own reliable channel, never the Reading stream (DESIGN §7.3)."""

    def __init__(self, hub: Hub):
        self.hub = hub

    async def PublishTag(self, request, context):  # noqa: N802
        changed = self.hub.publish_tag(request.tag)
        return pb.TagAck(ok=True, detail="" if changed else "stale/duplicate")

    async def DeleteTag(self, request, context):  # noqa: N802
        self.hub.delete_tag(request.id, request.version, request.origin_id)
        return pb.TagAck(ok=True)

    async def WatchTags(self, request, context):  # noqa: N802
        # bounded but never lossy — tags are reliable: an overflow ends the stream
        # (RESOURCE_EXHAUSTED) and the client resyncs from the snapshot.
        q: asyncio.Queue = asyncio.Queue(maxsize=RELIABLE_WATCH_MAX)
        # register BEFORE snapshotting (same as WatchCatalog): a tag caught in
        # both the snapshot and the live stream arrives twice, which the client
        # merges idempotently by id+version.
        self.hub.add_tag_watcher(q)
        try:
            for tag in self.hub.tag_snapshot():
                etype = pb.TagEvent.REMOVED if tag.deleted else pb.TagEvent.ADDED
                yield pb.TagEvent(type=etype, tag=tag)
            while True:
                event = await q.get()
                if event is None:            # overflow sentinel → end; the client resyncs
                    await _end_on_overflow(context)
                    return
                yield event
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_tag_watcher(q)


class SamplesServicer(_rpc.SamplesServicer):
    """Samples — the lab-wide sample catalog (DESIGN §18.2). Role-independent and
    structured exactly like Tags: reliable own channel, LWW merge, durable
    tombstones, snapshot-then-live watch. Ids must be safe ids."""

    def __init__(self, hub: Hub):
        self.hub = hub

    async def PublishSample(self, request, context):  # noqa: N802
        sample = request.sample
        if not is_safe_id(sample.id):
            return _pb.SampleAck(ok=False, detail="invalid sample id")
        changed = self.hub.publish_sample(sample)
        return _pb.SampleAck(ok=True, detail="" if changed else "stale/duplicate")

    async def DeleteSample(self, request, context):  # noqa: N802
        if not is_safe_id(request.id):
            return _pb.SampleAck(ok=False, detail="invalid sample id")
        self.hub.delete_sample(request.id, request.version, request.origin_id)
        return _pb.SampleAck(ok=True)

    async def WatchSamples(self, request, context):  # noqa: N802
        # bounded but never lossy, registered before the snapshot — as WatchTags
        q: asyncio.Queue = asyncio.Queue(maxsize=RELIABLE_WATCH_MAX)
        self.hub.add_sample_watcher(q)
        try:
            for sample in self.hub.sample_snapshot():
                etype = (_pb.SampleEvent.REMOVED if sample.deleted
                         else _pb.SampleEvent.ADDED)
                yield _pb.SampleEvent(type=etype, sample=sample)
            while True:
                event = await q.get()
                if event is None:            # overflow sentinel → end; the client resyncs
                    await _end_on_overflow(context)
                    return
                yield event
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_sample_watcher(q)


class ProjectsServicer(rpc.ProjectsServicer):
    """Projects — a shared experiment index (DESIGN §8.1). Role-independent and
    structured exactly like Tags: reliable own channel, LWW merge, tombstones,
    snapshot-then-live watch. NOT a file store (recordings stay in the data plane)."""

    def __init__(self, hub: Hub):
        self.hub = hub

    async def PublishProject(self, request, context):  # noqa: N802
        project = request.project
        if not is_safe_id(project.id):           # refuse BEFORE provisioning a repo for it
            return pb.ProjectAck(ok=False, detail="invalid project id")
        # A shared record may only carry a network remote (http(s), ssh, scp-like):
        # every member clones it. Blank anything else (an option-shaped or
        # '<transport>::' URL, a local/NAS path, git://) from any client, old ones
        # included — with Gitea on, the blank gets the stored or a provisioned remote
        # just below.
        if project.git_remote:
            try:
                check_remote_url(project.git_remote)
            except ValueError as exc:
                log.warning("project %r: dropped its git_remote (%s)", project.id, exc)
                project.git_remote = ""
        # Transparent dial: inherit the stored remote or provision one (blocking Gitea
        # HTTP on the hub's own pool, never on the event loop), waiting at most
        # PROVISION_DEADLINE_S; a slower Gitea's URL follows as a later UPDATED.
        await self.hub.attach_git_remote(project)
        changed = self.hub.publish_project(project)
        return pb.ProjectAck(ok=True, detail="" if changed else "stale/duplicate")

    async def DeleteProject(self, request, context):  # noqa: N802
        if not is_safe_id(request.id):
            return pb.ProjectAck(ok=False, detail="invalid project id")
        self.hub.delete_project(request.id, request.version, request.origin_id)
        return pb.ProjectAck(ok=True)

    async def WatchProjects(self, request, context):  # noqa: N802
        # bounded but never lossy — projects are reliable: an overflow ends the
        # stream (RESOURCE_EXHAUSTED) and the client resyncs from the snapshot.
        q: asyncio.Queue = asyncio.Queue(maxsize=RELIABLE_WATCH_MAX)
        self.hub.add_project_watcher(q)          # register BEFORE snapshot (no gap)
        try:
            for project in self.hub.project_snapshot():
                etype = (pb.ProjectEvent.REMOVED if project.deleted
                         else pb.ProjectEvent.ADDED)
                yield pb.ProjectEvent(type=etype, project=project)
            while True:
                event = await q.get()
                if event is None:            # overflow sentinel → end; the client resyncs
                    await _end_on_overflow(context)
                    return
                yield event
        except asyncio.CancelledError:      # client/stream went away — clean end
            pass
        finally:
            self.hub.remove_project_watcher(q)

    async def GetGitCredential(self, request, context):  # noqa: N802
        """Hand out the ephemeral push/pull credential for a provisioned repo. The
        client holds it in memory and injects it at git time — it is NEVER in the
        fanned-out record. Empty (ok=False) when the project has no transparent-git
        repo (native dial, unknown project, or Gitea not configured)."""
        cred = self.hub.git_credential(request.project_id)
        if cred is None:
            return pb.GitCredential(ok=False)
        url, user, password = cred
        return pb.GitCredential(ok=True, url=url, username=user, password=password)


class DocsServicer(rpc.DocsServicer):
    """Live collaborative editing (DESIGN §10.x). One bidirectional Session per
    client multiplexes every doc room it joins; the hub is a DUMB relay of opaque
    Yjs update bytes + presence, never parsing the CRDT. Role-independent and
    ADDITIVE like Tags/Projects — an old client that never opens a Session is
    unaffected."""

    def __init__(self, hub: Hub):
        self.hub = hub

    async def Session(self, request_iterator, context):  # noqa: N802
        # this client's single out-stream. Deliberately UNBOUNDED (unlike the reliable
        # watch queues): doc_join replays a room's whole update log into it, so a cap
        # could make a large room unjoinable.
        outq: asyncio.Queue = asyncio.Queue()
        members: dict[str, DocMember] = {}         # doc_id -> our membership
        agent = "?"

        async def reader() -> None:
            nonlocal agent
            try:
                async for msg in request_iterator:
                    which = msg.WhichOneof("msg")
                    if which == "hello":
                        agent = msg.hello.agent_id or "?"
                        outq.put_nowait(pb.DocServerMsg(welcome=pb.Welcome(
                            session_id=_uuid.uuid4().hex,
                            contract_version=CONTRACT_VERSION,
                            hub_version=HUB_VERSION)))
                    elif which == "join":
                        doc_id = msg.join.doc_id
                        if doc_id in members:
                            continue
                        member = DocMember(outq, msg.join.actor or agent)
                        if self.hub.doc_join(doc_id, member):
                            members[doc_id] = member
                    elif which == "leave":
                        member = members.pop(msg.leave.doc_id, None)
                        if member is not None:
                            self.hub.doc_leave(msg.leave.doc_id, member)
                    elif which == "update":
                        member = members.get(msg.update.doc_id)
                        if member is not None:
                            self.hub.doc_update(msg.update.doc_id, member,
                                                msg.update.update, msg.update.compaction)
                    elif which == "awareness":
                        member = members.get(msg.awareness.doc_id)
                        if member is not None:
                            self.hub.doc_awareness(msg.awareness.doc_id, member,
                                                   msg.awareness.state)
                    elif which == "snapshot":
                        member = members.get(msg.snapshot.doc_id)
                        if member is not None:
                            self.hub.doc_snapshot(msg.snapshot.doc_id, member,
                                                  msg.snapshot.text)
            finally:
                outq.put_nowait(None)              # sentinel → the generator stops

        rtask = asyncio.create_task(reader())
        try:
            while True:
                item = await outq.get()
                if item is None:
                    break
                yield item
        finally:
            rtask.cancel()
            for doc_id, member in list(members.items()):   # leave every joined room
                self.hub.doc_leave(doc_id, member)
            log.info("docs client disconnected: %s (left %d room(s))",
                     agent, len(members))


# --------------------------------------------------------------------------- #
#  Store (DESIGN §7.4 / §12.1) — durable historic data, both directions:
#  sync (agent→hub: GetSyncState + PushChunk) and read (client→hub: as a
#  resolver tier). Thin wrappers over a ZarrStore (the same store the app runs).
# --------------------------------------------------------------------------- #
import numpy as np

# The most values one ReadRaw / ReadRawTrace builds for a client that does not page
# (RawRequest.max_values == 0, an old app): samples for a scalar read, scans x bins
# for a trace read. A window over it aborts RESOURCE_EXHAUSTED, counted before
# anything is read (a whole response used to be built first: +248 MB of RSS for 2M
# samples, then a send over the message cap).
_LEGACY_MAX_SCALARS = 3_000_000
_LEGACY_MAX_TRACE_VALUES = 6_000_000


# A hub run without HUB_STORE_DIR (or whose store failed to open under
# HUB_STORE_OPTIONAL=1) is live-only: its read RPCs answer empty, but it must not
# pretend to take sync, or every agent reports 'synced' and re-uploads its whole
# history each pass into nothing.
_NO_STORE = ("hub has no durable store (HUB_STORE_DIR unset or failed to open) — "
             "sync refused")
_NO_VIDEO_STORE = ("hub has no video store (HUB_VIDEO_DIR / HUB_STORE_DIR unset or "
                   "failed to open) — sync refused")


def _chunk_from_pb(req) -> dict:
    if req.dtype == "trace":
        t = np.asarray(req.t, dtype="f8")
        m = int(req.m) or (len(req.y) // len(t) if len(t) else 0)
        y = np.asarray(req.y, dtype="f8").reshape(len(t), m) if m else np.zeros((0, 0))
        return {"dtype": "trace", "t": t, "y": y, "x": np.asarray(req.x, dtype="f8")}
    return {"dtype": "scalar", "t": np.asarray(req.t, dtype="f8"),
            "v": np.asarray(req.v, dtype="f8")}


class StoreServicer(rpc.StoreServicer):
    """Durable historic data. Every RPC does blocking Zarr disk I/O + a protobuf
    build of the result, so it runs in a THREAD-POOL executor (like
    BackupServicer) — otherwise one slow historic Query stalls the single event
    loop that also carries every live stream. ReadRaw/ReadRawTrace count the
    window first and hand the store's numpy arrays to the proto directly (no
    per-sample Python floats or lists). The hub's ZarrStore serializes concurrent
    access behind its own RLock (DESIGN §21.2).

    With no store (a live-only hub) the read RPCs answer empty and the sync RPCs
    (GetSyncState, PushChunk) abort FAILED_PRECONDITION.

    ``rollups`` (a hub.rollups.RollupScheduler, or None) is told of every
    accepted push, so the hub finalizes what it was synced."""

    def __init__(self, store, rollups=None):
        self.store = store
        self.rollups = rollups

    @staticmethod
    async def _run(fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    async def GetSyncState(self, request, context):  # noqa: N802
        if self.store is None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, _NO_STORE)

        def work():
            return pb.SyncState(epochs=[
                pb.EpochLen(source=s, epoch=e, n=n)
                for (s, e), n in self.store.epoch_lengths().items()])
        return await self._run(work)

    async def PushChunk(self, request, context):  # noqa: N802
        """Append one synced chunk via apply_chunk, which validates it and, when
        the request carries ``start``, appends it only at the epoch's committed
        n. A stale offset aborts ABORTED (the detail names the n the epoch
        holds); a malformed or refused chunk aborts INVALID_ARGUMENT. Nothing
        is appended in either case. A hub without a store aborts
        FAILED_PRECONDITION. An accepted chunk is noted with the rollup
        scheduler, which finalizes the epoch later (hub.rollups)."""
        if self.store is None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, _NO_STORE)
        # Imported here, not at module level: only a hub with a store needs the
        # store engine (main._open_store imports it the same way).
        from ferrodac.store import ChunkRejected, OffsetMismatch
        try:
            chunk = _chunk_from_pb(request)
        except ValueError as exc:                     # y not k x m, ...
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"malformed chunk: {exc}")
        start = request.start if request.HasField("start") else None

        def work():
            return self.store.apply_chunk(request.source, request.epoch, chunk,
                                          expect_start=start)
        try:
            n = await self._run(work)
        except OffsetMismatch as exc:
            await context.abort(grpc.StatusCode.ABORTED, str(exc))
        except ChunkRejected as exc:
            log.warning("sync: refused a chunk for %s/%s: %s", request.source,
                        request.epoch, exc)
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        if self.rollups is not None:
            self.rollups.note_push(request.source, request.epoch)
        return pb.ChunkAck(n=n)

    async def ListSources(self, request, context):  # noqa: N802
        if self.store is None:
            return pb.Sources()

        def work():
            out = []
            for key in self.store.sources():
                name, unit, dtype = self.store.source_meta(key)
                out.append(pb.SourceInfo(key=key, name=name, unit=unit, dtype=dtype))
            return pb.Sources(sources=out)
        return await self._run(work)

    async def _read(self, rpc_name, request, context, work):
        """Run a read ``work`` in the executor. A failure is logged as an ERROR
        with its traceback (rate-limited per RPC and source, ``errors.report``)
        and aborts INTERNAL: an empty success would tell the reader "no data
        here", which an export or a cache then records as the truth."""
        try:
            return await self._run(work)
        except Exception as exc:                    # noqa: BLE001 — becomes a status
            report(log, f"store {rpc_name}", key=request.source, level=logging.ERROR)
            await context.abort(grpc.StatusCode.INTERNAL,
                                f"{rpc_name} {request.source!r}: "
                                f"{type(exc).__name__}: {exc}")

    async def GetCoverage(self, request, context):  # noqa: N802
        if self.store is None:
            return pb.Coverage()

        def work():                                 # an unknown source covers []
            return pb.Coverage(intervals=[
                pb.Interval(t0=a, t1=b)
                for (a, b) in self.store.coverage(request.source)])
        return await self._read("GetCoverage", request, context, work)

    async def Query(self, request, context):  # noqa: N802
        if self.store is None:
            return pb.Series()

        def work():
            qx, qy = self.store.query(request.source, request.t0, request.t1,
                                      request.max_points or 2000)
            return pb.Series(x=[float(v) for v in qx], y=[float(v) for v in qy])
        return await self._read("Query", request, context, work)

    async def ReadRaw(self, request, context):  # noqa: N802
        """Full-res samples in [t0, t1], COUNTED first (store.count_raw) so no
        response over the cap is ever built. The cap is the request's max_values,
        else _LEGACY_MAX_SCALARS. Over it: a paging client (max_values > 0) gets
        an empty RawScalar whose total_values is the count, and splits the
        window; an old client gets RESOURCE_EXHAUSTED. A store failure aborts
        INTERNAL (see _read)."""
        if self.store is None:
            return pb.RawScalar()
        paging = request.max_values > 0
        cap = request.max_values if paging else _LEGACY_MAX_SCALARS

        def work():
            n = self.store.count_raw(request.source, request.t0, request.t1)
            if n > cap:
                return n, None
            rt, rv = self.store.read_raw(request.source, request.t0, request.t1)
            # numpy-direct: no per-sample Python floats or lists (HY-6)
            return n, pb.RawScalar(t=np.asarray(rt, dtype="f8"),
                                   v=np.asarray(rv, dtype="f8"),
                                   total_values=len(rt))
        n, resp = await self._read("ReadRaw", request, context, work)
        if resp is not None:
            return resp
        if paging:
            return pb.RawScalar(total_values=n)
        await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                            f"ReadRaw {request.source!r}: {n} samples in the window, "
                            f"over the {cap} a non-paging read may return")

    async def ReadRawTrace(self, request, context):  # noqa: N802
        """Full-res trace scans in [t0, t1] as per-epoch blocks, each naming its
        epoch. Bounded like ReadRaw: the window's scans x bins
        (store.count_raw_trace) against max_values, else
        _LEGACY_MAX_TRACE_VALUES."""
        if self.store is None:
            return pb.RawTrace()
        paging = request.max_values > 0
        cap = request.max_values if paging else _LEGACY_MAX_TRACE_VALUES

        def work():
            n = self.store.count_raw_trace(request.source, request.t0, request.t1)
            if n > cap:
                return n, None
            out, total = pb.RawTrace(), 0
            for key, times, Y, x in self.store.read_raw_trace_blocks(
                    request.source, request.t0, request.t1):
                Y = np.asarray(Y, dtype="f8")
                m = int(Y.shape[1]) if Y.ndim == 2 else 0
                total += Y.size
                # numpy-direct and built in place: RawTrace(blocks=[...]) would
                # copy each finished block through a serialized bytes object (HY-6)
                out.blocks.add(t=np.asarray(times, dtype="f8"), y=Y.reshape(-1),
                               x=np.asarray(x, dtype="f8"), m=m, epoch=str(key))
            out.total_values = total
            return n, out
        n, resp = await self._read("ReadRawTrace", request, context, work)
        if resp is not None:
            return resp
        if paging:
            return pb.RawTrace(total_values=n)
        await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                            f"ReadRawTrace {request.source!r}: {n} values in the "
                            f"window, over the {cap} a non-paging read may return")


class BackupServicer(rpc.BackupServicer):
    """Project backup admin (DESIGN §20): browse the backend folder tree, point a
    project at a folder (claiming an existing backup if the marker matches), and
    download a project as a self-contained zip. All work runs in an executor — the
    mirror/zip is blocking file I/O. Allow-all auth like the other services."""

    def __init__(self, hub: Hub):
        self.hub = hub

    def _backup(self):
        return getattr(self.hub, "_backup", None)

    async def ListBackupFolders(self, request, context):  # noqa: N802
        b = self._backup()
        if b is None:
            return pb.FolderList(path=request.path)
        loop = asyncio.get_running_loop()
        folders = await loop.run_in_executor(None, b.list_folders, request.path)
        return pb.FolderList(path=request.path, folders=[
            pb.BackupFolder(name=f["name"], path=f["path"], project_id=f["project_id"],
                            project_name=f["project_name"], has_children=f["has_children"])
            for f in folders])

    async def SetProjectBackup(self, request, context):  # noqa: N802
        b = self._backup()
        if b is None:
            return pb.BackupInfo(ok=False, detail="Backup is not configured on this hub.")
        pid = request.project_id
        rec = self.hub._projects.get(pid) if is_safe_id(pid) else None
        if rec is None or rec.deleted:          # only a LIVE project gets a backup folder
            return pb.BackupInfo(ok=False, detail="Unknown project.")
        name = rec.name
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, b.set_folder, pid, name, request.folder)
        if res["ok"]:
            await loop.run_in_executor(None, b.mirror, pid, name)   # populate it now
        return pb.BackupInfo(ok=res["ok"], detail=res["detail"], claimed=res["claimed"],
                             folder=res["folder"], last_backup=b.last_backup(pid))

    async def GetProjectBackup(self, request, context):  # noqa: N802
        b = self._backup()
        if b is None:
            return pb.BackupInfo(ok=False, detail="Backup is not configured on this hub.")
        pid = request.project_id
        if not is_safe_id(pid):
            return pb.BackupInfo(ok=False, detail="Unknown project.")
        return pb.BackupInfo(ok=True, folder=b.folder_of(pid), last_backup=b.last_backup(pid))

    async def DownloadProject(self, request, context):  # noqa: N802
        import os
        import shutil
        import tempfile

        import grpc
        b = self._backup()
        if b is None:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "Backup not configured")
        if not is_safe_id(request.project_id):   # before any temp dir is made
            await context.abort(grpc.StatusCode.NOT_FOUND, "Unknown project")
        work = tempfile.mkdtemp(prefix="ferrodac-dl-")
        loop = asyncio.get_running_loop()
        try:
            path = await loop.run_in_executor(
                None, b.make_zip, request.project_id, os.path.join(work, "project.zip"))
            if not path:
                await context.abort(grpc.StatusCode.NOT_FOUND, "Unknown project")
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(1 << 20)        # 1 MiB frames
                    if not chunk:
                        break
                    yield pb.FileChunk(data=chunk)
        finally:
            shutil.rmtree(work, ignore_errors=True)


_VIDEO_SLICE = 1 << 20        # 1 MiB per streamed segment message (matches Backup)
_DEFAULT_MAX_SEGMENT_BYTES = 1 << 30


def _max_segment_bytes() -> int:
    """The PushSegment upload cap: env HUB_MAX_SEGMENT_BYTES (a positive integer),
    else 1 GiB. A malformed or non-positive value logs a warning and keeps the
    default rather than stopping the hub at import."""
    raw = os.environ.get("HUB_MAX_SEGMENT_BYTES", "").strip()
    if not raw:
        return _DEFAULT_MAX_SEGMENT_BYTES
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n <= 0:
        log.warning("HUB_MAX_SEGMENT_BYTES=%r is not a positive integer; using %d",
                    raw, _DEFAULT_MAX_SEGMENT_BYTES)
        return _DEFAULT_MAX_SEGMENT_BYTES
    return n


# A pushed segment is buffered whole in memory before import: past this many bytes
# the upload aborts RESOURCE_EXHAUSTED instead of growing the buffer without bound.
MAX_SEGMENT_BYTES = _max_segment_bytes()


class VideoStoreServicer(rpc.VideoStoreServicer):
    """Ambient video segments (DESIGN §9.3 phase 3): store-and-forward + on-demand
    backfill, a thin wrapper over the hub's VideoStore. Blocking file I/O runs in
    the thread-pool executor (like StoreServicer) so a multi-MB segment transfer
    never stalls the single event loop that also carries every live stream. Auth
    is the reserved token seam (allow-all).

    With no video store the read RPCs answer empty and the sync RPCs
    (GetVideoState, PushSegment) abort FAILED_PRECONDITION."""

    def __init__(self, video_store):
        self.store = video_store

    @staticmethod
    async def _run(fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    async def GetVideoState(self, request, context):  # noqa: N802
        if self.store is None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, _NO_VIDEO_STORE)

        def work():
            return pb.VideoState(have=[
                pb.VideoHaveKey(cam=cam, key=key)
                for (cam, key) in self.store.have()])
        return await self._run(work)

    async def PushSegment(self, request_iterator, context):  # noqa: N802
        """Store one streamed segment (header on the first message); acks the
        bytes written, or 0 when the hub already held a segment at that t0. A
        hub without a video store aborts FAILED_PRECONDITION before reading the
        stream; an upload past MAX_SEGMENT_BYTES aborts RESOURCE_EXHAUSTED as
        soon as it crosses the cap; a stream with no message aborts
        INVALID_ARGUMENT; a hub video disk below DISK_FLOOR_GB free refuses the
        import RESOURCE_EXHAUSTED ('hub disk low'); and a segment the hub does
        not end up holding (the file never landed, no data) aborts INTERNAL, so
        the client never marks it synced. No refusal writes anything; the
        agent's sync pass fails and runs again on its next tick."""
        if self.store is None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, _NO_VIDEO_STORE)
        cap = MAX_SEGMENT_BYTES
        cam = None
        t0 = t1 = 0.0
        buf = bytearray()
        async for msg in request_iterator:               # header on the first message
            if cam is None:
                cam, t0, t1 = msg.cam, msg.t0, msg.t1
            if len(buf) + len(msg.data) > cap:
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                    f"segment exceeds the hub's {cap}-byte upload cap")
            buf += msg.data
        if cam is None:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                "empty PushSegment stream")
        free = await self._run(self.store.free_gb)
        if free < DISK_FLOOR_GB:
            log.warning("video: refused a segment for %s: hub disk low (%.1f GB free, "
                        "floor %.1f GB)", cam, free, DISK_FLOOR_GB)
            await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                f"hub disk low ({free:.1f} GB free, floor "
                                f"{DISK_FLOOR_GB:.1f} GB)")
        data = bytes(buf)

        def work():
            n = self.store.import_segment(cam, t0, t1, data)
            if n == 0:                                   # 'already held' or not stored
                key = seg_key(t0)
                if not any(seg_key(e["t0"]) == key for e in self.store.segments(cam)):
                    return None
            return n
        n = await self._run(work)
        if n is None:
            await context.abort(grpc.StatusCode.INTERNAL, "segment not stored")
        return pb.VideoSegmentAck(bytes=n)

    async def ListVideoCameras(self, request, context):  # noqa: N802
        if self.store is None:
            return pb.VideoCameras()
        return await self._run(lambda: pb.VideoCameras(cams=self.store.cameras()))

    async def GetVideoCoverage(self, request, context):  # noqa: N802
        if self.store is None:
            return pb.Coverage()

        def work():
            try:
                return pb.Coverage(intervals=[
                    pb.Interval(t0=a, t1=b)
                    for (a, b) in self.store.coverage(request.source)])
            except Exception:                            # noqa: BLE001 — unknown camera
                return pb.Coverage()
        return await self._run(work)

    async def PullSegment(self, request, context):  # noqa: N802
        if self.store is None:
            return

        def work():
            e = self.store.segment_entry_at(request.cam, request.t)
            if e is None:
                return None
            data = self.store.read_segment_bytes(request.cam, e["t0"])
            return None if data is None else (e["t0"], e["t1"], data)
        got = await self._run(work)
        if got is None:                                  # a gap the hub also lacks → empty stream
            return
        t0, t1, data = got
        first = True
        for i in range(0, len(data), _VIDEO_SLICE):
            sl = data[i:i + _VIDEO_SLICE]
            if first:
                yield pb.VideoSegment(cam=request.cam, t0=t0, t1=t1, data=sl)
                first = False
            else:
                yield pb.VideoSegment(data=sl)
