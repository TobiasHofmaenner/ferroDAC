"""The hub persists tags (JSON backend) so it's authoritative across a restart.

Tags used to live only in RAM on the hub — lost on restart, unlike the data
(durable in Zarr). This pins the JSON TagBackend: persist on change (atomically),
reload on construction, LWW edits + delete tombstones survive.
"""

import os
import tempfile

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402
from hub.core import Hub                                     # noqa: E402


def test_hub_persists_tags_across_restart():
    path = os.path.join(tempfile.mkdtemp(), "tags.json")
    h = Hub(tags_path=path)
    assert h.publish_tag(pb.Tag(id="t1", t=1000.0, label="start", version=1))
    assert h.publish_tag(pb.Tag(id="t2", t=1010.0, label="spike", version=1))
    assert os.path.exists(path)                  # _mark_dirty flushes sync (no loop)

    # a fresh hub (restart) reloads them → authoritative
    assert {t.label for t in Hub(tags_path=path).tag_snapshot()} == {"start", "spike"}

    # an LWW edit persists as the new current
    h.publish_tag(pb.Tag(id="t1", t=1000.0, label="start (edited)", version=2))
    h2 = Hub(tags_path=path)
    assert h2._tags["t1"].label == "start (edited)" and h2._tags["t1"].version == 2

    # a delete tombstone persists (so the delete propagates after a restart)
    h2.delete_tag("t2", version=2)
    h3 = Hub(tags_path=path)
    assert h3._tags["t2"].deleted is True

    # a stale write is rejected — and not persisted as current
    assert not h3.publish_tag(pb.Tag(id="t1", t=1.0, label="stale", version=1))
    assert Hub(tags_path=path)._tags["t1"].label == "start (edited)"

    # project membership (the curation lens) persists too
    h3.publish_tag(pb.Tag(id="t3", t=2.0, label="grouped", version=1,
                          projects=["projA", "projB"]))
    assert list(Hub(tags_path=path)._tags["t3"].projects) == ["projA", "projB"]


def test_no_path_is_in_memory_only():
    h = Hub()                                    # no persistence configured
    assert h.publish_tag(pb.Tag(id="x", t=1.0, version=1))
    assert len(h.tag_snapshot()) == 1            # works in RAM, just not durable


# -- the reliable watcher queues are bounded (HY-7) ----------------------------
# Tags/projects/prompts watchers used to be unbounded asyncio.Queues: a viewer that
# stopped reading grew its queue forever. They are now capped at RELIABLE_WATCH_MAX;
# an overflow drains the backlog and enqueues a None sentinel, and the watch stream
# ends with RESOURCE_EXHAUSTED so the client reconnects and resyncs from the snapshot.

import asyncio                                               # noqa: E402


class _AbortError(Exception):
    pass


class _Ctx:
    """A grpc.aio context stand-in whose abort raises (as the real one does)."""

    def __init__(self):
        self.code = None

    async def abort(self, code, detail=""):
        self.code = code
        raise _AbortError(detail)


def test_publish_tag_never_raises_with_a_full_watcher():
    h = Hub()
    q = asyncio.Queue(maxsize=3)
    h.add_tag_watcher(q)
    for i in range(10):                          # overflows the watcher several times
        assert h.publish_tag(pb.Tag(id=f"t{i}", t=float(i), version=1))
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items and items[0] is None            # the consumer meets the sentinel first


def _seed_and_flood(kind):
    """(hub, servicer-generator factory, flood(n)) for one reliable channel; the hub
    holds exactly one item so the watch's snapshot is a single event."""
    from hub.service import ProjectsServicer, TagsServicer, ViewerServicer
    h = Hub()
    if kind == "tags":
        h.publish_tag(pb.Tag(id="seed", t=0.0, version=1))
        watch = lambda ctx: TagsServicer(h).WatchTags(pb.WatchTagsRequest(), ctx)  # noqa: E731
        flood = lambda n: [h.publish_tag(pb.Tag(id=f"t{i}", t=float(i), version=1))  # noqa: E731
                           for i in range(n)]
    elif kind == "projects":
        h.publish_project(pb.Project(id="seed", name="seed", version=1))
        watch = lambda ctx: ProjectsServicer(h).WatchProjects(  # noqa: E731
            pb.WatchProjectsRequest(), ctx)
        flood = lambda n: [h.publish_project(pb.Project(id=f"p{i}", version=1))  # noqa: E731
                           for i in range(n)]
    else:
        agent_outq = object()
        h.prompt_opened(pb.WirePrompt(id="seed", question="?"), agent_outq)
        watch = lambda ctx: ViewerServicer(h).WatchPrompts(  # noqa: E731
            pb.WatchPromptsRequest(), ctx)
        flood = lambda n: [h.prompt_opened(pb.WirePrompt(id=f"q{i}"), agent_outq)  # noqa: E731
                           for i in range(n)]
    return h, watch, flood


def _watchers(h, kind):
    return {"tags": h._tag_watchers, "projects": h._project_watchers,
            "prompts": h._prompt_watchers}[kind]


@pytest.mark.parametrize("kind", ["tags", "projects", "prompts"])
def test_watch_streams_end_on_overflow(kind):
    import grpc
    from hub.core import RELIABLE_WATCH_MAX

    async def run(ctx):
        h, watch, flood = _seed_and_flood(kind)
        gen = watch(ctx)
        await gen.__anext__()                    # the snapshot — the watcher is registered
        assert len(_watchers(h, kind)) == 1
        flood(RELIABLE_WATCH_MAX + 1)            # a viewer that stopped reading overflows
        return h, gen

    async def aborts():
        ctx = _Ctx()
        h, gen = await run(ctx)
        with pytest.raises(_AbortError):
            await gen.__anext__()
        assert ctx.code == grpc.StatusCode.RESOURCE_EXHAUSTED
        assert not _watchers(h, kind)            # the stream's finally unregistered it

    async def ends_without_context():
        h, gen = await run(None)
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()
        assert not _watchers(h, kind)

    asyncio.run(aborts())
    asyncio.run(ends_without_context())
