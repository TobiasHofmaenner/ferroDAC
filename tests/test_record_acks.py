"""RecordSync reads the hub's Ack (net/records.py; 1.4.x "no silent failures").

The hub answers every Publish: ``ok=True, detail=""`` (taken), ``ok=True,
detail="stale/duplicate"`` (it kept what it had: the same version or a newer one) or
``ok=False`` (refused, e.g. an invalid id). An answered record leaves the pending map;
a record the hub did not keep is judged against the hub's own copy (the Watch) and an
edit that was really lost is said once. Fake stubs throughout, plus one real in-process
hub (integration) for the same-version collision of the sync study's repro 1.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

pytest.importorskip("grpc")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402

from ferrodac.core.samples import Sample                    # noqa: E402
from ferrodac.core.tag import Marker                         # noqa: E402
from ferrodac.net import convert, records                    # noqa: E402

STALE = records.STALE


def _m(mid="t1", version=1, deleted=False, label="x"):
    return Marker(mid, 1.0, label=label, version=version, deleted=deleted)


def _wire(mid="t1", version=1, deleted=False, label="x"):
    return convert.tag_to_proto(_m(mid, version, deleted, label))


def _rpc_error(code):
    import grpc
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(),
                                details="link down")


class _TagsHub:
    """A fake Tags stub answering each Publish/Delete with a scripted ack:
    ``answers`` maps a tag id to ``(ok, detail)`` (default: taken); ``raises`` maps
    an id to an exception. ``events`` is what WatchTags yields (wire tags)."""

    def __init__(self, answers=None, raises=None, events=()):
        self.answers = dict(answers or {})
        self.raises = dict(raises or {})
        self.events = list(events)
        self.calls: list = []

    def _ack(self, rid):
        if rid in self.raises:
            raise self.raises[rid]
        ok, detail = self.answers.get(rid, (True, ""))
        return pb.TagAck(ok=ok, detail=detail)

    async def PublishTag(self, req):  # noqa: N802
        self.calls.append(("publish", req.tag.id, req.tag.version, req.tag.deleted))
        return self._ack(req.tag.id)

    async def DeleteTag(self, req):  # noqa: N802
        self.calls.append(("delete", req.id, req.version, True))
        return self._ack(req.id)

    def WatchTags(self, req):  # noqa: N802
        events = self.events

        async def gen():
            for w in events:
                yield pb.TagEvent(type=pb.TagEvent.UPDATED, tag=w)
        return gen()


def _tagsync(stub, said):
    from ferrodac.net.tags import HubTagSync
    s = HubTagSync("127.0.0.1:1", agent_id="B",
                   on_refused=lambda key, msg: said.append((key, msg)))
    s._stub = stub
    return s


def _session(s, *, watch=True):
    """One session's replay, then (optionally) the watch, on a fresh loop."""
    async def run():
        await s._replay()
        if watch:
            await s._watch()
    asyncio.run(run())


def _live(s, *records):
    """Publish ``records`` as a connected client does: each one sent at once, by
    ``_send_one`` on the client's loop."""
    async def run():
        s._loop = asyncio.get_running_loop()
        try:
            for r in records:
                s.publish(r)
            for _ in range(10):
                await asyncio.sleep(0)
        finally:
            s._loop = None
    asyncio.run(run())


# -- taken -----------------------------------------------------------------------------
def test_a_taken_record_leaves_pending_and_is_re_sent_once_quietly():
    """A taken record is no longer replayed on every reconnect. The hub acks before
    its coalesced flush, so the next session sends a taken tag once more, quietly:
    the hub still holding it answers 'stale/duplicate' and that is the end of it."""
    said: list = []
    hub = _TagsHub()
    s = _tagsync(hub, said)
    s.publish(_m("t1", 2))
    _session(s, watch=False)
    assert hub.calls == [("publish", "t1", 2, False)]
    assert s._pending == {} and said == []
    hub.answers["t1"] = (True, STALE)             # the hub has it on disk
    _session(s, watch=False)                      # next reconnect: one quiet re-send
    assert hub.calls[1] == ("publish", "t1", 2, False) and said == []
    _session(s, watch=False)                      # …and no more
    assert len(hub.calls) == 2 and s._taken == {} and s._pending == {}


def test_a_taken_record_the_hub_lost_is_taken_back(caplog):
    """The hub died between its ack and its flush: the quiet re-send of the next
    session puts the tag back, logged, said to no one."""
    said: list = []
    hub = _TagsHub()
    s = _tagsync(hub, said)
    s.publish(_m("t1", 2))
    _session(s, watch=False)
    with caplog.at_level(logging.INFO, logger="hub.tags"):
        _session(s, watch=False)                  # the restarted hub takes it again
    assert hub.calls == [("publish", "t1", 2, False)] * 2 and said == []
    assert any("no longer had it" in r.getMessage() for r in caplog.records)


def test_a_live_delete_is_taken_and_leaves_pending():
    """DeleteTag always lands (the hub bumps the version): the tombstone is answered
    and no longer replayed on every reconnect. Its one quiet re-send goes through
    PublishTag, never DeleteTag (whose bump could wipe a newer peer edit)."""
    said: list = []
    hub = _TagsHub()
    s = _tagsync(hub, said)
    _live(s, _m("gone", 3, deleted=True))         # the user deletes it, connected
    assert hub.calls == [("delete", "gone", 3, True)] and s._pending == {}
    hub.answers["gone"] = (True, STALE)
    _session(s, watch=False)
    assert hub.calls[1:] == [("publish", "gone", 3, True)] and said == []
    _session(s, watch=False)
    assert len(hub.calls) == 2


def test_an_older_ack_does_not_drop_a_newer_pending_edit():
    """v3 in flight, then the user edits again (v4): v3's ack must not take v4 out
    of the pending map."""
    said: list = []
    hub = _TagsHub()
    s = _tagsync(hub, said)
    v3 = _wire("t1", 3)
    s._pending["t1"] = (v3, True)
    s.publish(_m("t1", 4))                        # not running: queued for replay
    asyncio.run(s._send_one(v3))
    assert "t1" in s._pending and s._pending["t1"][0].version == 4


# -- stale/duplicate: judged against the hub's copy -----------------------------------
def test_a_plain_re_send_is_silent():
    """The connect-time catalog push meets mostly records the hub already holds:
    'stale/duplicate' + the same record on the watch = nothing lost, nothing said."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)}, events=[_wire("t1", 2, label="x")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 2), resync=True)
    _session(s)
    assert said == [] and s._pending == {} and s._contested == {}
    assert s.refused() == {}


def test_a_live_edit_superseded_by_a_newer_hub_version_is_said_once(caplog):
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)},
                   events=[_wire("t1", 5, label="A-edit")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3, label="B-edit"))        # an offline edit, replayed
    with caplog.at_level(logging.WARNING, logger="hub.tags"):
        _session(s)
    assert len(said) == 1
    key, msg = said[0]
    assert key == "tag:t1:v3:superseded"
    assert "“B-edit”" in msg and "superseded" in msg and "“A-edit”" in msg
    assert any("superseded" in r.getMessage() and "t1" in r.getMessage()
               for r in caplog.records)
    assert s._pending == {} and s.refused() == {"t1": (3, records.SUPERSEDED)}
    _session(s)                                   # a reconnect: not resent, not re-said
    assert [c for c in hub.calls if c[0] == "publish"] == [("publish", "t1", 3, False)]
    assert len(said) == 1


def test_a_same_version_collision_is_said_even_for_a_catalog_copy():
    """Repro 1 of the sync study: A and B both edit v2 -> v3; the hub keeps A's and
    refuses B's as 'stale/duplicate'. The hub holding ANOTHER v3 proves B's v3 never
    reached it, so it is a lost edit even when it rode the connect-time push."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)},
                   events=[_wire("t1", 3, label="A-edit")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3, label="B-edit-offline"), resync=True)
    _session(s)
    assert [k for k, _ in said] == ["tag:t1:v3:conflict"]
    assert "same version" in said[0][1] and "“A-edit”" in said[0][1]


def test_a_catalog_copy_behind_the_hub_is_news_not_a_lost_edit():
    """A bench that was away pushes its catalog; peers edited some tags meanwhile.
    Those copies are just old — the watch brings the newer versions — so nothing
    is said for them."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE), "t2": (True, STALE)},
                   events=[_wire("t1", 5, label="newer"),
                           _wire("t2", 4, deleted=True)])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3), resync=True)
    s.publish(_m("t2", 3), resync=True)
    _session(s)
    assert said == [] and s._contested == {}


def test_a_known_hub_copy_judges_a_live_refusal_at_once():
    """The watch already delivered the hub's v5 when a live v4 comes back
    'stale/duplicate': judged at once, not parked."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)})
    s = _tagsync(hub, said)
    s._hub_copy["t1"] = _wire("t1", 5, label="peer")
    asyncio.run(s._send_one(_wire("t1", 4, label="mine")))
    assert [k for k, _ in said] == ["tag:t1:v4:superseded"] and s._contested == {}


def test_a_live_edit_a_peer_deleted_is_said():
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)},
                   events=[_wire("t1", 4, deleted=True, label="x")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3, label="mine"))
    _session(s)
    assert [k for k, _ in said] == ["tag:t1:v3:deleted"]
    assert "deleted it" in said[0][1]


def test_a_replayed_tombstone_goes_through_publish_and_its_loss_is_said():
    """The live-delete vs replayed-tombstone asymmetry is kept: a delete queued
    offline is replayed through PublishTag (never DeleteTag, whose version bump would
    wipe a newer peer edit). When the hub refuses it because a peer edited the tag
    later, the tag is live again everywhere — and that is now said."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)},
                   events=[_wire("t1", 5, label="edited later")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3, deleted=True, label="doomed"))   # offline: queued
    _session(s)
    assert ("publish", "t1", 3, True) in hub.calls
    assert not any(c[0] == "delete" for c in hub.calls)
    assert [k for k, _ in said] == ["tag:t1:v3:delete_undone"]
    assert "was deleted here" in said[0][1] and "it is back" in said[0][1]


def test_an_undone_delete_of_a_catalog_copy_does_not_claim_it_was_deleted_here():
    """A catalog tombstone may have come from a peer (C deleted it, this bench kept
    the tombstone): when a newer edit undid that delete, the notice must not say
    this bench deleted it."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)},
                   events=[_wire("t1", 5, label="edited later")])
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3, deleted=True, label="doomed"), resync=True)
    _session(s)
    assert [k for k, _ in said] == ["tag:t1:v3:delete_undone"]
    assert "was deleted, but another bench" in said[0][1]
    assert " here" not in said[0][1]


def test_a_newer_local_edit_replaces_an_unjudged_contest():
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)})
    s = _tagsync(hub, said)
    asyncio.run(s._send_one(_wire("t1", 3)))      # refused; the hub's copy not seen
    assert "t1" in s._contested
    s.publish(_m("t1", 4))                        # the user edits again
    assert "t1" not in s._contested               # judged on its own answer instead


def test_an_unjudged_contest_is_asked_again_next_session():
    """'stale/duplicate' and the session ended before the hub's copy came: the
    next session replays the record rather than forgetting it."""
    said: list = []
    hub = _TagsHub(answers={"t1": (True, STALE)})
    s = _tagsync(hub, said)
    s.publish(_m("t1", 3))
    _session(s, watch=False)
    assert "t1" in s._contested and "t1" not in s._pending
    hub.answers.clear()                           # e.g. the hub lost it on a restore
    _session(s, watch=False)
    assert hub.calls.count(("publish", "t1", 3, False)) == 2
    assert s._contested == {} and s._pending == {} and said == []


# -- ok=False -------------------------------------------------------------------------
def test_a_refusal_is_said_once_and_kept_out_of_pending():
    said: list = []
    hub = _TagsHub(answers={"bad": (False, "invalid tag id")})
    s = _tagsync(hub, said)
    s.publish(_m("bad", 2, label="odd"))
    _session(s, watch=False)
    assert s._pending == {}
    assert said == [("tag:bad:v2:refused",
                     "The hub refused the tag “odd”: invalid tag id.")]
    _session(s, watch=False)
    assert len(hub.calls) == 1 and len(said) == 1


# -- the replay goes on; a lost link ends it ------------------------------------------
def test_a_failing_record_does_not_hold_back_the_rest_of_the_replay(caplog):
    from ferrodac.core import errors
    errors._reset_counts()
    said: list = []
    hub = _TagsHub(raises={"t0": RuntimeError("bad record")})
    s = _tagsync(hub, said)
    for i in range(3):
        s.publish(_m(f"t{i}"))
    with caplog.at_level(logging.WARNING, logger="hub.tags"):
        _session(s, watch=False)
    assert [c[1] for c in hub.calls] == ["t0", "t1", "t2"]
    assert list(s._pending) == ["t0"]             # only the failing one waits
    assert any("tag replay failed [t0]" in r.getMessage() for r in caplog.records)


def test_a_lost_link_ends_the_replay_and_keeps_everything_pending():
    import grpc
    said: list = []
    hub = _TagsHub(raises={f"t{i}": _rpc_error(grpc.StatusCode.UNAVAILABLE)
                           for i in range(3)})
    s = _tagsync(hub, said)
    for i in range(3):
        s.publish(_m(f"t{i}"))
    with pytest.raises(grpc.aio.AioRpcError):
        _session(s, watch=False)
    assert len(hub.calls) == 1                    # not 3 doomed RPCs
    assert sorted(s._pending) == ["t0", "t1", "t2"]


# -- the other kinds ------------------------------------------------------------------
class _ProjectsHub:
    def __init__(self, ack=(True, ""), raises=None, events=()):
        self.ack = ack
        self.raises = raises
        self.events = list(events)
        self.calls: list = []

    async def PublishProject(self, req):  # noqa: N802
        self.calls.append(req.project.id)
        if self.raises is not None:
            raise self.raises
        return pb.ProjectAck(ok=self.ack[0], detail=self.ack[1])

    def WatchProjects(self, req):  # noqa: N802
        events = self.events

        async def gen():
            for w in events:
                yield pb.ProjectEvent(type=pb.ProjectEvent.UPDATED, project=w)
        return gen()


def _rec(pid="p1", version=4, name="Run A", **kw):
    rec = {"id": pid, "name": name, "version": version, "deleted": False,
           "sources": ["a/b"], "windows": [], "layouts": {"Main": '{"layout": {}}'},
           "modified": "2026-12-15T10:00:00", "git_remote": ""}
    rec.update(kw)
    return rec


def _projsync(stub, said):
    from ferrodac.net.projects import HubProjectSync
    s = HubProjectSync("127.0.0.1:1", agent_id="B",
                       on_refused=lambda key, msg: said.append((key, msg)))
    s._stub = stub
    return s


def test_project_send_failures_are_reported_like_tags_and_samples(caplog):
    from ferrodac.core import errors
    errors._reset_counts()
    s = _projsync(_ProjectsHub(raises=RuntimeError("boom")), [])
    with caplog.at_level(logging.WARNING, logger="hub.projects"):
        asyncio.run(s._send_one(convert.project_to_proto(_rec())))
    assert any("project publish failed [p1]" in r.getMessage() for r in caplog.records)


def test_a_taken_project_is_not_re_sent():
    """The hub does not keep project tombstones: a re-sent project could undo a
    peer's delete, so a taken project is not sent again."""
    hub = _ProjectsHub()
    s = _projsync(hub, [])
    s.publish(_rec())
    _session(s, watch=False)
    _session(s, watch=False)
    assert hub.calls == ["p1"] and s._pending == {} and s._taken == {}


def test_which_publish_the_hub_has_taken():
    """For the end of the app: whether our last publish is at the hub, though its record has
    not come back."""
    s = _projsync(_ProjectsHub(), [])
    assert s.took("p1") == 0
    s.publish(_rec(version=4))
    assert s.took("p1") == 0 and s.unanswered()
    _session(s, watch=False)
    assert s.took("p1") == 4 and s.took("p2") == 0
    s.publish(_rec(version=5))                          # not answered yet
    assert s.took("p1") == 0
    for no in ((True, "stale/duplicate"), (False, "invalid project id")):
        s = _projsync(_ProjectsHub(ack=no), [])
        s.publish(_rec(version=4))
        _session(s, watch=False)
        assert s.took("p1") == 0 and not s.unanswered()


def test_a_refused_project_is_said_by_name():
    said: list = []
    s = _projsync(_ProjectsHub(ack=(False, "invalid project id")), said)
    s.publish(_rec(pid="p1", name="Shared run"))
    _session(s, watch=False)
    assert said == [("project:p1:v4:refused",
                     "The hub refused the project “Shared run”: invalid project id.")]
    assert s._pending == {}


def test_a_project_re_send_the_hub_filled_in_is_still_a_duplicate():
    """The hub attaches git_remote (transparent dial) and re-stamps modified when it
    reloads a project from its folder: the same edit, not a colleague's."""
    said: list = []
    theirs = convert.project_to_proto(_rec(git_remote="https://git.example/o/p1.git",
                                           modified="2026-12-15T11:30:00"))
    s = _projsync(_ProjectsHub(ack=(True, STALE), events=[theirs]), said)
    s.publish(_rec())
    _session(s)
    assert said == [] and s._contested == {}


def test_two_benches_bumping_one_project_version_is_said():
    """Repro 4 of the sync study: both benches bump v4 -> v5 with different
    layouts; the hub keeps the first. The second bench is told."""
    said: list = []
    theirs = convert.project_to_proto(_rec(version=5, layouts={"Main": '{"A": 1}'}))
    s = _projsync(_ProjectsHub(ack=(True, STALE), events=[theirs]), said)
    s.publish(_rec(version=5, layouts={"Main": '{"B": 1}'}))
    _session(s)
    assert [k for k, _ in said] == ["project:p1:v5:conflict"]
    assert "“Run A”" in said[0][1]


def test_samples_read_the_ack_too():
    said: list = []

    class _SamplesHub:
        calls = 0

        async def PublishSample(self, req):  # noqa: N802
            _SamplesHub.calls += 1
            return pb.SampleAck(ok=True, detail=STALE)

        def WatchSamples(self, req):  # noqa: N802
            async def gen():
                yield pb.SampleEvent(type=pb.SampleEvent.UPDATED, sample=pb.Sample(
                    id="s1", name="wafer (theirs)", version=4))
            return gen()

    from ferrodac.net.samples import HubSampleSync
    s = HubSampleSync("127.0.0.1:1", on_refused=lambda k, m: said.append((k, m)))
    s._stub = _SamplesHub()
    s.publish(Sample("s1", "wafer (mine)", version=3))
    _session(s)
    assert [k for k, _ in said] == ["sample:s1:v3:superseded"]
    assert "“wafer (mine)”" in said[0][1]


def test_a_failing_refusal_observer_never_breaks_the_channel(caplog):
    from ferrodac.core import errors
    from ferrodac.net.tags import HubTagSync
    errors._reset_counts()

    def boom(key, msg):
        raise RuntimeError("observer bug")

    s = HubTagSync("127.0.0.1:1", on_refused=boom)
    s._stub = _TagsHub(answers={"t1": (False, "no")})
    s.publish(_m("t1"))
    with caplog.at_level(logging.WARNING, logger="hub.tags"):
        _session(s, watch=False)                  # does not raise
    assert any("tag refusal notice failed" in r.getMessage() for r in caplog.records)


# -- the app: one status line per burst -----------------------------------------------
def _pump(qapp, cond, timeout=4.0):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    return cond()


def _forget_said_refusals():
    """The settings store lives for the whole test session: start from none said."""
    from ferrodac.ui._common import app_settings
    from ferrodac.ui.hubclient import _REFUSALS_SAID_KEY
    app_settings().remove(_REFUSALS_SAID_KEY)


@pytest.mark.ui
def test_refusal_notices_are_said_once_and_a_burst_is_summarised(qapp, make_window):
    """The hub controller shows one status line per burst of refusals (the sentence
    for one, a count for several) and never the same refusal twice in a run."""
    _forget_said_refusals()
    w = make_window()
    shown = []
    w.hub.records_refused.connect(shown.append)
    w.hub._on_record_refused_gui("tag:t1:v3:superseded", "Your edit to the tag “x” …")
    w.hub._on_record_refused_gui("tag:t1:v3:superseded", "Your edit to the tag “x” …")
    assert _pump(qapp, lambda: bool(shown))
    assert shown == ["Your edit to the tag “x” …"]
    assert w.statusBar().currentMessage() == "Your edit to the tag “x” …"
    w.hub._on_record_refused_gui("tag:t1:v3:superseded", "again")   # said already
    w.hub._on_record_refused_gui("tag:t2:v1:conflict", "two")
    w.hub._on_record_refused_gui("project:p:v5:conflict", "three")
    assert _pump(qapp, lambda: len(shown) == 2)
    assert "2 of your edits" in shown[1]


@pytest.mark.ui
def test_a_lasting_collision_is_said_once_across_app_runs(qapp, make_window):
    """A and B both edited tag t1 v2 -> v3 and the hub kept A's; B keeps its own v3
    (a same-version peer copy is not taken), so every connect of B pushes it, meets
    the same refusal and RecordSync reports it again. Two app lifetimes over the
    same collision show it once; a new one is still shown."""
    _forget_said_refusals()
    key, msg = "tag:t1:v3:conflict", "Your edit to the tag “t1” collided …"
    shown: list = []
    first = make_window()
    first.hub.records_refused.connect(shown.append)
    first.hub._refused_cb(key, msg)              # from the record worker thread
    assert _pump(qapp, lambda: bool(shown))
    second = make_window()                       # the next launch
    second.hub.records_refused.connect(shown.append)
    second.hub._refused_cb(key, msg)
    second.hub._refused_cb("tag:t2:v1:refused", "The hub refused the tag “t2”: no.")
    assert _pump(qapp, lambda: len(shown) == 2)
    assert shown == [msg, "The hub refused the tag “t2”: no."]


@pytest.mark.ui
def test_a_refusal_notice_outlasts_the_next_status_line(qapp, make_window):
    """The status line is replaced at once by the next message — at connect, the
    hub's own "connected" line — so the sync read-out keeps a marker until it is
    clicked; clicking it opens the Log, where each refusal is a WARNING."""
    _forget_said_refusals()
    w = make_window()
    w.log_dock.setVisible(False)
    marker = w.sync_status._not_kept
    assert marker.isHidden()
    w.hub._on_record_refused_gui("tag:t9:v2:conflict", "Your edit to the tag “t9” …")
    assert _pump(qapp, lambda: not marker.isHidden())
    w._on_hub_status("Cloud viewer: hub connected")
    assert w.statusBar().currentMessage() == "Cloud viewer: hub connected"
    assert not marker.isHidden() and "“t9”" in marker.toolTip()
    marker.click()
    assert marker.isHidden() and not w.log_dock.isHidden()


# -- a real in-process hub ------------------------------------------------------------
@pytest.mark.integration
def test_a_same_version_collision_through_a_real_hub_is_said():
    """Two clients against the real hub (server/hub): A's v3 lands first, B's
    offline v3 is answered 'stale/duplicate' and B is told — the detail string the
    client keys on is the hub's own."""
    from hub.main import build_server

    from ferrodac.net.tags import HubTagSync

    async def run():
        server, hub = build_server()
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        addr = f"127.0.0.1:{port}"
        said: list = []
        a = HubTagSync(addr, agent_id="A")
        b = HubTagSync(addr, agent_id="B", on_refused=lambda k, m: said.append((k, m)))
        a.publish(_m("t1", 3, label="A-edit"))
        a.start()
        try:
            for _ in range(50):
                await asyncio.sleep(0.1)
                if hub.tags.get("t1") is not None:
                    break
            b.publish(_m("t1", 3, label="B-edit-offline"))
            b.start()
            for _ in range(50):
                await asyncio.sleep(0.1)
                if said:
                    break
        finally:
            await asyncio.to_thread(a.stop)
            await asyncio.to_thread(b.stop)
            await server.stop(grace=0.5)
        return said, hub.tags.get("t1").label

    said, kept = asyncio.run(run())
    assert kept == "A-edit"
    assert [k for k, _ in said] == ["tag:t1:v3:conflict"], said
