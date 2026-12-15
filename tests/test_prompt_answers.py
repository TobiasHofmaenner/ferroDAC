"""Typed prompt answers (G12, R0 item 14): every answer is checked against its prompt's
kind once, in the store, whichever surface it came from.

  * ``core.interaction.coerce_answer``: per kind, what is accepted (and typed) and what
    is refused; a value-less answer or a bare trigger is never read as True;
  * the store (``PendingInteractions``): a refused answer leaves the prompt open, never
    calls the driver, says why (``refused``); a mistyped timeout default is not given;
  * the local UI (inbox and toast), the local API (``device.respond``) and the hub path
    (a viewer's PromptResponse through ``HubAgent`` into the app) — valid and invalid
    answers per kind;
  * a refused hub answer: the agent closes the prompt on the hub as "refused: <reason>"
    and asks the same question again under a new hub id — the prompt events a 1.4.0
    viewer sees, over a real in-process hub, and the viewer's own handlers bringing the
    card back answerable;

Most behaviour tests use only names that exist on 1.4.0 (so they fail there on the
behaviour, not on an import).
"""

import asyncio
import types

import pytest

from ferrodac.core.interaction import (
    ACKNOWLEDGE, CHOICE, CONFIRM, TEXT, Prompt)

pb = pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")


# -- coerce_answer: the one shared check ----------------------------------------------
_OPTS = ["FC", "SEM"]

_VALID = [
    (CONFIRM, [], True, True),
    (CONFIRM, [], False, False),
    (CHOICE, _OPTS, "SEM", "SEM"),
    (CHOICE, [1, 2], "2", 2),                 # the hub carries options as text
    (CHOICE, [1, 2], 2, 2),
    (CHOICE, [], True, True),                 # no options: rendered as a single OK
    (TEXT, [], "sample 7", "sample 7"),
    (ACKNOWLEDGE, [], True, True),
    ("scan-select", [], True, True),          # an unknown kind renders a single OK
]


@pytest.mark.parametrize("kind,options,answer,typed", _VALID)
def test_coerce_answer_accepts_and_types(kind, options, answer, typed):
    from ferrodac.core.interaction import coerce_answer
    p = Prompt("d", "?", kind=kind, options=options)
    got = coerce_answer(p, answer)
    assert got == typed and type(got) is type(typed)
    assert coerce_answer(p, got) == got                  # idempotent


def test_coerce_answer_trigger_is_only_an_acknowledgement():
    from ferrodac.core.interaction import TRIGGER, AnswerRefused, coerce_answer
    for kind, options in ((ACKNOWLEDGE, []), (CHOICE, []), ("scan-select", [])):
        assert coerce_answer(Prompt("d", "?", kind=kind, options=options), TRIGGER) is True
    for kind, options in ((CONFIRM, []), (CHOICE, _OPTS), (TEXT, [])):
        with pytest.raises(AnswerRefused, match="trigger"):
            coerce_answer(Prompt("d", "?", kind=kind, options=options), TRIGGER)


_INVALID = [
    (CONFIRM, [], "yes"), (CONFIRM, [], "no"), (CONFIRM, [], 1), (CONFIRM, [], 0),
    (CONFIRM, [], ""), (CONFIRM, [], None),
    (CHOICE, _OPTS, "TOF"), (CHOICE, _OPTS, True), (CHOICE, _OPTS, 0), (CHOICE, _OPTS, None),
    (CHOICE, [1, 2], True),                   # True == 1, but it is not option 1
    (CHOICE, [], False), (CHOICE, [], "x"),
    (TEXT, [], ""), (TEXT, [], "   "), (TEXT, [], 42), (TEXT, [], True), (TEXT, [], None),
    (ACKNOWLEDGE, [], False), (ACKNOWLEDGE, [], "ok"), (ACKNOWLEDGE, [], 1),
    (ACKNOWLEDGE, [], None),
    ("scan-select", [], "x"),
]


@pytest.mark.parametrize("kind,options,answer", _INVALID)
def test_coerce_answer_refuses(kind, options, answer):
    from ferrodac.core.interaction import AnswerRefused, coerce_answer
    with pytest.raises(AnswerRefused) as ei:
        coerce_answer(Prompt("d", "?", kind=kind, options=options), answer)
    assert str(ei.value)                                 # a reason to say
    assert isinstance(ei.value, ValueError)


def test_value_less_wire_answers_are_refused_for_every_kind_and_falsy():
    from ferrodac.core.interaction import (
        NO_ANSWER, TRIGGER, AnswerRefused, coerce_answer)
    assert not NO_ANSWER and not TRIGGER                 # never a truthy yes
    for kind in (CONFIRM, CHOICE, TEXT, ACKNOWLEDGE, "scan-select"):
        with pytest.raises(AnswerRefused, match="no value"):
            coerce_answer(Prompt("d", "?", kind=kind, options=_OPTS), NO_ANSWER)


# -- the store: refused answers leave the prompt open ----------------------------------
def test_store_refuses_a_mismatched_answer_and_keeps_the_prompt(qapp):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    called, resolved, refused = [], [], []
    store.resolved.connect(resolved.append)
    p = Prompt("dev-1", "Vent the chamber?", kind=CONFIRM, severity="critical")
    store.add(p, called.append)
    with pytest.raises(ValueError):
        store.resolve(p.id, "no", by="connector:x")       # truthy, and not a bool
    assert called == [] and store.get(p.id) is not None

    store.refused.connect(lambda p, by, why: refused.append((p.id, by, why)))
    for bad in ("yes", 1, None):
        with pytest.raises(ValueError):
            store.resolve(p.id, bad, by="connector:x")
    assert called == [] and resolved == []               # the driver never heard it
    assert store.get(p.id) is not None                   # still open, still critical
    assert [r[:2] for r in refused] == [(p.id, "connector:x")] * 3
    assert "true or false" in refused[0][2]

    assert store.resolve(p.id, True, by="operator") is True
    assert called == [True] and resolved[-1].answer is True


@pytest.mark.parametrize("kind,options,answer,typed", [
    (CONFIRM, [], False, False),
    (CHOICE, [1, 2], "2", 2),
    (TEXT, [], "abc", "abc"),
    (ACKNOWLEDGE, [], True, True),
])
def test_store_respond_returns_the_typed_answer(qapp, kind, options, answer, typed):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    called = []
    p = Prompt("dev-1", "?", kind=kind, options=options)
    store.add(p, called.append)
    assert store.respond(p.id, answer, by="operator") == typed
    assert called == [typed]
    assert store.respond(p.id, answer, by="operator") is None     # gone: first one won


def test_store_timeout_default_must_fit_the_kind(qapp):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    got = []
    bad = Prompt("d", "?", kind=CONFIRM, timeout=10, on_timeout="yes")
    store.add(bad, got.append)
    store._timed_out(bad.id)
    assert got == [] and store.get(bad.id) is not None   # a mistyped default is not given

    good = Prompt("d", "?", kind=CHOICE, options=["A", "B"], timeout=10, on_timeout="B")
    store.add(good, got.append)
    store._timed_out(good.id)
    assert got == ["B"] and store.get(good.id) is None


# -- the local UI: inbox and toast ----------------------------------------------------
@pytest.mark.parametrize("kind,options,click,typed", [
    (CONFIRM, [], "Yes", True),
    (CONFIRM, [], "No", False),
    (CHOICE, _OPTS, "SEM", "SEM"),
    (CHOICE, [], "OK", True),
    (ACKNOWLEDGE, [], "OK", True),
    ("scan-select", [], "OK", True),
])
def test_inbox_buttons_answer_typed(qapp, kind, options, click, typed):
    from qtpy.QtWidgets import QPushButton
    from ferrodac.ui.interactions import PendingInteractions, RequestsPanel

    store = PendingInteractions()
    panel = RequestsPanel(store)
    try:
        got = []
        p = Prompt("dev-1", "?", kind=kind, options=options)
        store.add(p, got.append)
        next(b for b in panel.findChildren(QPushButton) if b.text() == click).click()
        assert got == [typed] and store.get(p.id) is None
    finally:
        panel.deleteLater()


def test_inbox_text_answer_is_typed(qapp):
    from qtpy.QtWidgets import QLineEdit, QPushButton
    from ferrodac.ui.interactions import PendingInteractions, RequestsPanel

    store = PendingInteractions()
    panel = RequestsPanel(store)
    try:
        got = []
        p = Prompt("dev-1", "Sample id?", kind=TEXT)
        store.add(p, got.append)
        panel.findChildren(QLineEdit)[0].setText("S-7")
        next(b for b in panel.findChildren(QPushButton) if b.text() == "Submit").click()
        assert got == ["S-7"]
    finally:
        panel.deleteLater()


def test_ui_responders_refuse_without_raising(qapp, monkeypatch):
    """A mistyped answer reaching a UI responder (inbox or toast) is refused quietly (no
    exception out of a Qt slot); the request stays open and the driver is not called."""
    from qtpy.QtWidgets import QWidget
    from ferrodac.ui import interactions
    from ferrodac.ui.interactions import PendingInteractions, RequestsPanel, RequestToast

    store = PendingInteractions()
    panel = RequestsPanel(store)
    host = QWidget()
    toast = RequestToast(store, parent=host)
    try:
        got = []
        p = Prompt("dev-1", "Vent?", kind=CONFIRM, severity="critical")
        store.add(p, got.append)
        assert not panel._responder(p.id)("yes")
        responders = []                       # the toast's own answer callback
        monkeypatch.setattr(interactions, "build_answer_controls",
                            lambda prompt, respond: responders.append(respond) or [])
        toast.present(p)
        assert not responders[0]("yes")
        assert got == [] and store.get(p.id) is not None
    finally:
        panel.deleteLater()
        host.deleteLater()


# -- the app: local API and hub answers -----------------------------------------------
class _AgentFakeHub:
    """The agent-side prompt face of HubController (records what the app tells it)."""
    actor = "bench-a"
    roles = (True, False)
    connected = True
    read_tier = None
    video_backfill = None

    def __init__(self):
        self.published, self.closed, self.reissued = [], [], []

    def hub_sources(self):
        return []

    def publish_prompt(self, p):
        self.published.append(p)

    def close_prompt(self, pid, answer_text="", by=""):
        self.closed.append((pid, answer_text, by))

    def reissue_prompt(self, pid, answer_text="", by=""):
        self.reissued.append((pid, answer_text, by))
        return "new-" + pid

    def respond_remote_prompt(self, pid, answer, by=""):
        pass

    def disconnect(self):
        pass


_API_CASES = [
    # kind, options, valid answer, refused answers
    (CONFIRM, [], True, ["no", 1, None]),
    (CHOICE, _OPTS, "FC", ["TOF", True, None]),
    (TEXT, [], "S-7", [42, "", "  ", None, True]),
    (ACKNOWLEDGE, [], True, [False, "ok", None]),
]


@pytest.mark.ui
@pytest.mark.parametrize("kind,options,good,bads", _API_CASES)
def test_local_api_answers_are_typed_per_kind(control_surface, kind, options, good, bads):
    from ferrodac.core.control import ControlError

    w, s = control_surface
    w.hub = _AgentFakeHub()
    called = []
    p = Prompt("dev-1", "Question?", kind=kind, options=options)
    w.interactions.add(p, called.append)
    for bad in bads:
        with pytest.raises(ControlError, match="refused"):
            s.dispatch("device.respond", {"id": p.id, "answer": bad}, scope="control")
        assert w.interactions.get(p.id) is not None
    assert called == []
    assert "Answer refused" in w.statusBar().currentMessage()      # said locally
    res = s.dispatch("device.respond", {"id": p.id, "answer": good}, scope="control")
    assert res["answer"] == good and called == [good]


def _hub_answer(w, prompt_id, **value):
    """Deliver a viewer's PromptResponse exactly as the agent hands it to the app: through
    a (never started) HubAgent's _handle_prompt_response into _on_agent_prompt_answered."""
    from ferrodac.net.agent import HubAgent
    ag = HubAgent("127.0.0.1:1", agent_id="t",
                  on_prompt_response=w._on_agent_prompt_answered)
    ag._handle_prompt_response(pb.PromptResponse(id=prompt_id, by="viewer-b", **value))


_HUB_CASES = [
    # kind, options, valid wire values (→ typed), refused wire values
    (CONFIRM, [], [({"boolean": True}, True), ({"boolean": False}, False)],
     [{"text": "yes"}, {"trigger": True}, {}]),
    (CHOICE, _OPTS, [({"text": "SEM"}, "SEM")],
     [{"text": "TOF"}, {"boolean": True}, {"trigger": True}, {}]),
    (TEXT, [], [({"text": "S-7"}, "S-7")],
     [{"text": ""}, {"boolean": True}, {"trigger": True}, {}]),
    (ACKNOWLEDGE, [], [({"boolean": True}, True), ({"trigger": True}, True)],
     [{"boolean": False}, {"text": "ok"}, {}]),
]


@pytest.mark.ui
@pytest.mark.parametrize("kind,options,goods,bads", _HUB_CASES)
def test_hub_answers_are_typed_per_kind(control_surface, kind, options, goods, bads):
    """A viewer's answer over the hub gets the same check as a local one. A refused one
    leaves the prompt open here (no driver call, no provenance tag, no close) and is
    re-asked on the hub as "refused: <reason>"."""
    w, _s = control_surface
    w.hub = _AgentFakeHub()

    def tags_for(pid):
        return [m for m in w.dashboard.markers.all()
                if m.kind == "interaction" and m.payload.get("prompt_id") == pid]

    for value, typed in goods:
        called = []
        p = Prompt("dev-1", "Question?", kind=kind, options=options)
        w.interactions.add(p, called.append)
        _hub_answer(w, p.id, **value)
        assert called == [typed], value
        assert w.interactions.get(p.id) is None and tags_for(p.id)
        assert w.hub.closed[-1][0] == p.id and w.hub.reissued == []

    for value in bads:
        called = []
        p = Prompt("dev-1", "Question?", kind=kind, options=options, severity="critical")
        w.interactions.add(p, called.append)
        w.hub.closed.clear()
        _hub_answer(w, p.id, **value)
        assert called == [], value                        # never reached the driver
        assert w.interactions.get(p.id) is not None       # still open locally
        assert tags_for(p.id) == [] and w.hub.closed == []
        pid, text, by = w.hub.reissued[-1]
        assert pid == p.id and text.startswith("refused: ") and by == "hub:viewer-b"
        assert "Answer refused" in w.statusBar().currentMessage()


@pytest.mark.ui
def test_a_refused_hub_answer_then_a_good_one(control_surface):
    """After a refusal the question is still answerable: a typed answer from any surface
    resolves it once (the critical prompt never proceeded by itself in between)."""
    w, _s = control_surface
    w.hub = _AgentFakeHub()
    called = []
    p = Prompt("dev-1", "Vent the chamber?", kind=CONFIRM, severity="critical")
    w.interactions.add(p, called.append)
    _hub_answer(w, p.id, text="yes")
    _hub_answer(w, p.id)                                  # no value at all
    assert called == [] and len(w.hub.reissued) == 2
    _hub_answer(w, p.id, boolean=True)
    assert called == [True] and w.interactions.get(p.id) is None


@pytest.mark.ui
def test_an_agent_and_viewer_bench_keeps_its_own_reissued_prompt(control_surface):
    """A bench that is agent AND viewer (the default) gets its own prompt events echoed
    back on its viewer stream. The refusal's close of the old hub id and the re-ask under
    the new one must neither withdraw its own open prompt nor add a duplicate "remote"
    card; a typed answer then resolves it once. The same holds for the hub closing the
    bench's prompts when its agent session drops (the agent re-publishes them)."""
    w, _s = control_surface
    w.hub = _AgentFakeHub()                              # reissue → "new-<local id>"
    called = []
    p = Prompt("dev-1", "Vent the chamber?", kind=CONFIRM, severity="critical")
    w._on_device_prompt(p, called.append)
    _hub_answer(w, p.id, text="yes")                     # refused → re-asked on the hub
    new_id = "new-" + p.id
    w._on_remote_prompt_closed(p.id)                     # echo: the old hub id closed
    w._on_remote_prompt_opened(pb.WirePrompt(
        id=new_id, device_uuid="dev-1", question=p.question, kind="confirm",
        severity="critical"))                            # echo: the re-ask
    assert [q.id for q in w.interactions.pending()] == [p.id]
    assert not w._remote_prompt_ids
    _hub_answer(w, p.id, boolean=True)                   # (the agent maps new_id → p.id)
    assert called == [True] and w.interactions.count() == 0
    w._on_remote_prompt_closed(new_id)                   # echo of the final close
    assert w.interactions.count() == 0

    q = Prompt("dev-1", "Purge?", kind=CONFIRM)
    w._on_device_prompt(q, called.append)
    w._on_remote_prompt_closed(q.id)                     # hub: "agent disconnected"
    assert w.interactions.get(q.id) is not None and q.id not in w._remote_prompt_ids


# -- the agent: typed hand-over and the re-issue --------------------------------------
def _sent(ag):
    out = []
    ag._send = out.append
    return out


def _events(msgs):
    evs = []
    for m in msgs:
        ev = m.prompt
        which = ev.WhichOneof("ev")
        if which == "opened":
            evs.append(("opened", ev.opened.id, ev.opened.question))
        else:
            evs.append(("closed", ev.closed.id, ev.closed.answer_text, ev.closed.by))
    return evs


def test_agent_hands_on_value_less_answers_untyped_never_true():
    from ferrodac.net.agent import HubAgent

    got = []
    ag = HubAgent("127.0.0.1:1", agent_id="t",
                  on_prompt_response=lambda pid, a, by: got.append(a))
    ag._handle_prompt_response(pb.PromptResponse(id="p", by="v", boolean=True))
    ag._handle_prompt_response(pb.PromptResponse(id="p", by="v", text="SEM"))
    ag._handle_prompt_response(pb.PromptResponse(id="p", by="v", trigger=True))
    ag._handle_prompt_response(pb.PromptResponse(id="p", by="v"))
    assert got[0] is True and got[1] == "SEM"
    assert got[2] is not True and not got[2]              # a trigger is not a yes
    assert got[3] is not True and not got[3]              # nothing is not a yes

    from ferrodac.core.interaction import NO_ANSWER, TRIGGER
    assert got[2] is TRIGGER and got[3] is NO_ANSWER


def test_agent_reissue_closes_and_reopens_under_a_new_id():
    from ferrodac.net.agent import HubAgent

    got = []
    ag = HubAgent("127.0.0.1:1", agent_id="t",
                  on_prompt_response=lambda pid, a, by: got.append((pid, a)))
    sent = _sent(ag)
    wire = pb.WirePrompt(id="p1", device_uuid="lsc", question="Vent?", kind="confirm",
                         severity="critical", created=123.0)
    ag.publish_prompt(wire)
    new_id = ag.reissue_prompt("p1", "refused: a 'confirm' request takes true or false",
                               "hub:viewer-b")
    assert new_id and new_id != "p1"
    assert _events(sent) == [
        ("opened", "p1", "Vent?"),
        ("closed", "p1", "refused: a 'confirm' request takes true or false", "hub:viewer-b"),
        ("opened", new_id, "Vent?")]
    reopened = sent[-1].prompt.opened
    assert (reopened.kind, reopened.severity, reopened.created, reopened.device_uuid) == \
        ("confirm", "critical", 123.0, "lsc")             # the same question
    assert wire.id == "p1"                                 # the published wire untouched

    # answers: the new hub id maps to the local id; one still in flight for the old
    # hub id is dropped (it was meant for the question as asked before)
    ag._handle_prompt_response(pb.PromptResponse(id="p1", by="v", boolean=True))
    ag._handle_prompt_response(pb.PromptResponse(id=new_id, by="v", boolean=False))
    assert got == [("p1", False)]

    # a re-announce of the local prompt keeps its hub id; the mirror replays it
    sent.clear()
    ag.publish_prompt(wire)
    assert _events(sent) == [("opened", new_id, "Vent?")]

    async def replay():
        ag._stop = asyncio.Event()
        ag._outq = asyncio.Queue()
        ag._outq.put_nowait(None)
        return [m async for m in ag._outgen()]
    opened = [m.prompt.opened.id for m in asyncio.run(replay())
              if m.WhichOneof("msg") == "prompt"]
    assert opened == [new_id]

    # closing the local prompt closes it on the hub by the id the hub knows
    sent.clear()
    ag.close_prompt("p1", "No", "hub:v")
    assert _events(sent) == [("closed", new_id, "No", "hub:v")]
    assert ag.reissue_prompt("p1") is None                 # gone: nothing to re-ask


# -- end to end: a real in-process hub and a viewer as 1.4.0 sees it ------------------
async def _until(cond, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


@pytest.mark.integration
@pytest.mark.ui
def test_refused_hub_answer_close_and_reopen_end_to_end(qapp):
    """The bench (a real HubAgent, the app's own hub-answer handler, a real store) behind
    an in-process hub (the relay code of the deployed v1.2.1 hub); a viewer watches
    WatchPrompts and answers with RespondPrompt, as 1.4.0's HubPromptWatch does. A
    mistyped answer is acked by the hub, then the viewer sees the prompt closed as
    "refused: …" and the same question opened under a new id; an answer to the old id
    is refused by the hub; a typed answer to the new id resolves the local prompt once."""
    grpc = pytest.importorskip("grpc")
    rpc = pytest.importorskip("ferrodac_contract.v1.data_plane_pb2_grpc")
    from hub.main import build_server
    from ferrodac.net.agent import HubAgent
    from ferrodac.net.prompts import prompt_to_wire
    from ferrodac.ui.app import MainWindow
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    called = []
    inbox: list = []                                      # agent thread → test thread

    async def main():
        server, _hub = build_server()
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        addr = f"127.0.0.1:{port}"
        agent = HubAgent(addr, agent_id="bench",
                         on_prompt_response=lambda *a: inbox.append(a))
        events: list = []
        try:                                  # the hub stops whatever fails below
            bench = types.SimpleNamespace(    # the app's hub face: reissue → the agent
                interactions=store, _reissued_prompt_ids={},
                hub=types.SimpleNamespace(reissue_prompt=agent.reissue_prompt))
            store.resolved.connect(lambda e: agent.close_prompt(
                e.prompt.id, "Yes" if e.answer is True else str(e.answer), e.answered_by))
            agent.start()
            async with grpc.aio.insecure_channel(addr) as ch:
                viewer = rpc.ViewerStub(ch)
                call = viewer.WatchPrompts(pb.WatchPromptsRequest())

                async def watch():
                    async for ev in call:
                        events.append(ev)
                watcher = asyncio.create_task(watch())
                try:
                    await asyncio.sleep(0.3)

                    p = Prompt("lsc-uuid", "Vent the chamber?", kind=CONFIRM,
                               severity="critical")
                    store.add(p, called.append)
                    agent.publish_prompt(prompt_to_wire(p))
                    assert await _until(lambda: len(events) >= 1), "prompt never reached the viewer"

                    async def answer(pid, **value):
                        ack = await viewer.RespondPrompt(
                            pb.RespondPromptRequest(id=pid, by="viewer-a", **value))
                        return ack

                    async def settle():                       # run the app handler here
                        assert await _until(lambda: inbox), "the agent never got the answer"
                        pid, ans, by = inbox.pop(0)
                        MainWindow._on_agent_prompt_answered(bench, pid, ans, by)

                    ack = await answer(p.id, text="yes")      # mistyped: a string, not a bool
                    assert ack.ok                             # the hub acks on queueing
                    await settle()
                    assert await _until(lambda: len(events) >= 3), events
                    assert called == [] and store.get(p.id) is not None

                    new_id = events[2].opened.id
                    assert bench._reissued_prompt_ids == {new_id: p.id}
                    stale = await answer(p.id, boolean=True)  # the old card's answer
                    assert not stale.ok                       # closed on the hub

                    ack = await answer(new_id, boolean=True)
                    assert ack.ok
                    await settle()
                    assert await _until(lambda: len(events) >= 4), events
                finally:
                    watcher.cancel()
        finally:
            agent.stop()
            await server.stop(grace=0.5)
        return events

    events = asyncio.run(main())
    seq = [(e.WhichOneof("ev"), e.opened.id if e.WhichOneof("ev") == "opened"
            else e.closed.id) for e in events]
    first, new_id = seq[0][1], seq[2][1]
    assert seq == [("opened", first), ("closed", first), ("opened", new_id),
                   ("closed", new_id)], seq
    assert new_id != first
    assert events[1].closed.answer_text.startswith("refused: ")
    assert "true or false" in events[1].closed.answer_text
    assert events[1].closed.by == "hub:viewer-a"
    reopened = events[2].opened
    assert (reopened.question, reopened.kind, reopened.severity) == \
        ("Vent the chamber?", "confirm", "critical")
    assert events[3].closed.answer_text == "Yes"
    assert called == [True]                               # the driver heard one answer
    assert store.count() == 0


@pytest.mark.ui
def test_a_viewer_gets_the_reissued_card_back(control_surface):
    """The prompt events of a refusal, fed to the viewer handlers (unchanged since 1.4.0):
    the answered card goes, comes back under the new id, and answering it relays to the
    new id."""
    w, _s = control_surface

    class _ViewerHub(_AgentFakeHub):
        roles = (False, True)

        def __init__(self):
            super().__init__()
            self.responded = []

        def respond_remote_prompt(self, pid, answer, by=""):
            self.responded.append((pid, answer))

    w.hub = _ViewerHub()

    def wire(pid):
        return pb.WirePrompt(id=pid, device_uuid="lsc-uuid", question="Vent?",
                             kind="confirm", severity="critical")

    w._on_remote_prompt_opened(wire("hub-1"))
    assert w.interactions.resolve("hub-1", True, by="operator") is True
    w._on_remote_prompt_ack("hub-1", True, "")            # the hub queued it
    w._on_remote_prompt_closed("hub-1")                   # closed: "refused: …"
    assert w.interactions.get("hub-1") is None
    w._on_remote_prompt_opened(wire("hub-2"))             # the same question, new id
    assert w.interactions.get("hub-2") is not None
    assert w.interactions.resolve("hub-2", False, by="operator") is True
    assert w.hub.responded == [("hub-1", True), ("hub-2", False)]
