"""The device→app→device request/response channel (core.interaction).

Covers the whole channel end-to-end, mirroring the emit_tag suite:
  * the Qt-free Prompt entity round-trips through JSON (it crosses the wire);
  * the PendingInteractions store's add/resolve invokes the driver callback + records
    WHO answered, is first-responder-wins, and applies the timeout policy (a CRITICAL
    prompt never silently proceeds);
  * the Requests inbox renders offscreen and an inline answer resolves a prompt;
  * the device.prompts / device.respond control-surface verbs dispatch against a real
    MainWindow, and answer a prompt over a REAL localapi HTTP round-trip.
"""

import os
import tempfile

import pytest

from ferrodac.core.interaction import (
    ABORT, ACKNOWLEDGE, CHOICE, CONFIRM, STAY, TEXT, Prompt,
    prompt_from_dict, prompt_to_dict)


# -- the Qt-free entity ------------------------------------------------------
def test_prompt_defaults_and_json_roundtrip():
    p = Prompt("dev-1", "Retract the arm?", kind=CONFIRM, severity="critical",
               timeout=30, on_timeout=ABORT)
    assert p.id and p.created > 0                       # auto-minted id + created
    assert p.is_critical
    d = prompt_to_dict(p)
    import json
    json.dumps(d)                                       # strictly JSON-able (crosses the wire)
    back = prompt_from_dict(d)
    assert back.id == p.id and back.device_id == "dev-1"
    assert back.kind == CONFIRM and back.severity == "critical"
    # the timeout policy fields must survive the wire too (the device declares them)
    assert back.timeout == 30 and back.on_timeout == ABORT and back.created == p.created

    choice = Prompt("d", "Which detector?", kind=CHOICE, options=["FC", "SEM"])
    assert prompt_from_dict(prompt_to_dict(choice)).options == ["FC", "SEM"]
    assert prompt_from_dict({}) is None                 # junk in → None out


# -- the PendingInteractions store -------------------------------------------
def test_store_resolve_invokes_callback_and_records_responder(qapp):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    seen = []
    resolved = []
    store.resolved.connect(resolved.append)

    p = Prompt("dev-1", "Retract the arm?", kind=CONFIRM)
    store.add(p, seen.append)
    assert [pr.id for pr in store.pending()] == [p.id]
    assert store.count() == 1
    assert store.has_pending("dev-1") and not store.has_pending("dev-2")

    ok = store.resolve(p.id, True, by="operator")
    assert ok is True
    assert seen == [True]                               # the driver callback fired with the answer
    assert store.count() == 0 and store.get(p.id) is None
    rec = resolved[0]                                   # the resolved record carries the bookkeeping
    assert rec.answer is True and rec.answered_by == "operator"
    assert rec.answered_at is not None


def test_store_is_first_responder_wins(qapp):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    calls = []
    p = Prompt("dev-1", "OK?", kind=CONFIRM)
    store.add(p, calls.append)
    assert store.resolve(p.id, True, by="operator") is True
    assert store.resolve(p.id, False, by="connector") is False   # already answered → no-op
    assert calls == [True]                              # the callback ran exactly once


def test_store_withdraw_drops_without_invoking_callback(qapp):
    """withdraw() retires a device's open prompts WITHOUT answering them — no callback into
    a dead driver, no provenance tag (unlike resolve). Used when a device is removed."""
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    called, resolved = [], []
    store.resolved.connect(resolved.append)
    a = Prompt("dev-1", "?", kind=CONFIRM)
    b = Prompt("dev-2", "?", kind=CONFIRM)
    store.add(a, called.append)
    store.add(b, called.append)

    n = store.withdraw("dev-1")                          # only dev-1's prompt goes
    assert n == 1
    assert store.get(a.id) is None and store.get(b.id) is not None
    assert called == []                                 # NOT answered — no callback fired
    assert resolved == []                               # …and no provenance-tag signal
    assert store.withdraw("dev-1") == 0                 # idempotent — nothing left to withdraw


def test_store_withdraw_ids_drops_a_specific_prompt(qapp):
    """withdraw_ids() retires prompts BY id without answering — the device resolved that exact
    request on its own panel (?DONE), so it leaves the inbox without a callback."""
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    called, resolved = [], []
    store.resolved.connect(resolved.append)
    a = Prompt("dev-1", "?", kind=CONFIRM)
    b = Prompt("dev-1", "?", kind=CONFIRM)
    store.add(a, called.append)
    store.add(b, called.append)

    assert store.withdraw_ids(a.id) == 1                 # only that prompt id goes
    assert store.get(a.id) is None and store.get(b.id) is not None
    assert called == [] and resolved == []              # no callback, no provenance tag
    assert store.withdraw_ids(a.id) == 0                # idempotent


def test_store_resolve_records_callback_failure(qapp):
    """A driver on_response that throws must not break the store, and the resolved record
    must report the failure (ok=False) so the audit tag stays honest."""
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    resolved = []
    store.resolved.connect(resolved.append)

    def _boom(_answer):
        raise RuntimeError("ack write failed")
    p = Prompt("dev-1", "Retract the arm?", kind=CONFIRM)
    store.add(p, _boom)
    assert store.resolve(p.id, True) is True            # resolve still succeeds…
    assert store.count() == 0                            # …the prompt still closes…
    assert resolved[-1].ok is False                      # …but the record marks the failed callback
    assert resolved[-1].answer is True


def test_store_flood_guard_caps_open_prompts_per_device(qapp):
    from ferrodac.ui.interactions import PendingInteractions, _MAX_OPEN_PER_DEVICE

    store = PendingInteractions()
    for _ in range(_MAX_OPEN_PER_DEVICE + 5):
        store.add(Prompt("spammer", "?", kind=CONFIRM), lambda a: None)
    assert store.count() == _MAX_OPEN_PER_DEVICE        # excess prompts are dropped, not filed
    store.add(Prompt("other", "?", kind=CONFIRM), lambda a: None)
    assert store.count() == _MAX_OPEN_PER_DEVICE + 1    # a DIFFERENT device is unaffected


def test_store_timeout_policy(qapp):
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()

    # STAY: stays pending, never resolves
    p_stay = Prompt("d", "?", timeout=10, on_timeout=STAY)
    store.add(p_stay, lambda a: None)
    store._timed_out(p_stay.id)
    assert store.get(p_stay.id) is not None

    # ABORT: resolves with a None answer, tagged by="timeout:abort"
    aborted = []
    store.resolved.connect(aborted.append)
    p_abort = Prompt("d", "?", timeout=10, on_timeout=ABORT)
    store.add(p_abort, lambda a: None)
    store._timed_out(p_abort.id)
    assert store.get(p_abort.id) is None
    assert aborted[-1].answer is None and aborted[-1].answered_by == "timeout:abort"

    # a literal DEFAULT answer resolves with that value
    got = []
    p_def = Prompt("d", "?", kind=CONFIRM, timeout=10, on_timeout=False)
    store.add(p_def, got.append)
    store._timed_out(p_def.id)
    assert got == [False]

    # CRITICAL: a default answer is REFUSED — it never silently proceeds (stays pending)
    p_crit = Prompt("d", "?", kind=CONFIRM, severity="critical", timeout=10, on_timeout=True)
    store.add(p_crit, lambda a: None)
    store._timed_out(p_crit.id)
    assert store.get(p_crit.id) is not None             # still open — critical never auto-answers

    # CRITICAL + ABORT: the ONE auto-resolve a critical prompt DOES honour (it aborts,
    # it just never silently proceeds with a default answer)
    crit_aborts = []
    store.resolved.connect(crit_aborts.append)
    p_ca = Prompt("d", "?", kind=CONFIRM, severity="critical", timeout=10, on_timeout=ABORT)
    store.add(p_ca, lambda a: None)
    store._timed_out(p_ca.id)
    assert store.get(p_ca.id) is None                   # aborted…
    assert crit_aborts[-1].answered_by == "timeout:abort"   # …explicitly, not silently


# -- the Requests inbox (offscreen) ------------------------------------------
def test_requests_inbox_renders_and_inline_answer_resolves(qapp):
    from qtpy.QtWidgets import QPushButton
    from ferrodac.ui.interactions import PendingInteractions, RequestsPanel

    store = PendingInteractions()
    panel = RequestsPanel(store, device_name=lambda did: "Sim Arm")
    try:
        answered = []
        p = Prompt("dev-1", "Have you retracted the arm?", kind=CONFIRM)
        store.add(p, answered.append)                   # the panel rebuilds on store.changed

        assert "(1)" in panel._label.text()             # the badge count
        yes = [b for b in panel.findChildren(QPushButton) if b.text() == "Yes"]
        assert yes, "the confirm prompt did not auto-render a [Yes] button"
        yes[0].click()                                  # answer inline

        assert answered == [True]                       # the driver callback fired…
        assert store.count() == 0                        # …and the prompt left the inbox
        assert "Requests" == panel._label.text().split("  ")[0]
    finally:
        panel.deleteLater()


def test_answer_controls_auto_generate_from_kind(qapp):
    from qtpy.QtWidgets import QLineEdit, QPushButton
    from ferrodac.ui.interactions import build_answer_controls

    got = []
    # confirm → [Yes]/[No] answering True / False
    ctrls = build_answer_controls(Prompt("d", "?", kind=CONFIRM), got.append)
    no = next(w for w in ctrls if isinstance(w, QPushButton) and w.text() == "No")
    no.click()
    assert got == [False]                          # the False branch, not just Yes

    # choice → one button per option, each answering with that option
    got.clear()
    ctrls = build_answer_controls(Prompt("d", "?", kind=CHOICE, options=["A", "B"]),
                                  got.append)
    labels = [w.text() for w in ctrls if isinstance(w, QPushButton)]
    assert labels == ["A", "B"]
    ctrls[1].click()
    assert got == ["B"]

    # text → a field + submit answering with the typed string
    got.clear()
    ctrls = build_answer_controls(Prompt("d", "?", kind=TEXT), got.append)
    edit = next(w for w in ctrls if isinstance(w, QLineEdit))
    submit = next(w for w in ctrls if isinstance(w, QPushButton))
    submit.click()
    assert got == []                               # an EMPTY submit does not answer with ""
    edit.setText("42")
    submit.click()
    assert got == ["42"]

    # acknowledge → a single OK answering True
    got.clear()
    ctrls = build_answer_controls(Prompt("d", "?", kind=ACKNOWLEDGE), got.append)
    ctrls[0].click()
    assert got == [True]



# -- the arrival toast (offscreen) -------------------------------------------
def _toast_rig():
    """A shown 800x600 host with a RequestToast parented to it, over a fresh store."""
    from qtpy.QtWidgets import QWidget
    from ferrodac.ui.interactions import PendingInteractions, RequestToast

    host = QWidget()
    host.resize(800, 600)
    host.show()
    store = PendingInteractions()
    toast = RequestToast(store, parent=host)
    return host, store, toast


def _visible_push_buttons(toast):
    from qtpy.QtWidgets import QPushButton
    return [b for b in toast.findChildren(QPushButton) if b.isVisible()]


@pytest.mark.ui
def test_toast_second_arrival_has_no_ghost_buttons(qapp):
    """A second arrival REPLACES the banner's answer row: the first prompt's buttons
    must not linger (visible, and wired to the first prompt's id) beside the new ones."""
    host, store, toast = _toast_rig()
    try:
        got_a, got_b = [], []
        a = Prompt("dev-1", "A?", kind=CONFIRM)
        b = Prompt("dev-1", "B?", kind=CONFIRM)
        store.add(a, got_a.append)
        toast.present(a)
        store.add(b, got_b.append)
        toast.present(b)
        qapp.processEvents()                             # let any queued child shows land

        btns = _visible_push_buttons(toast)
        assert [w.text() for w in btns] == ["Yes", "No"]
        next(w for w in btns if w.text() == "No").click()
        assert got_b == [False]                          # the shown prompt (B) answered…
        assert got_a == [] and store.get(a.id) is not None   # …and A stays open
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.ui
def test_toast_sizes_to_content_when_presented_while_visible(qapp):
    """Presenting while the banner is already up sizes it to the NEW content (not a
    collapsed margins-only box)."""
    host, store, toast = _toast_rig()
    try:
        a = Prompt("dev-1", "A?", kind=CONFIRM)
        b = Prompt("dev-1", "B?", kind=CONFIRM)
        store.add(a)
        toast.present(a)
        assert toast.isVisible()
        store.add(b)
        toast.present(b)
        assert toast.height() > 40 and toast.width() > 100, \
            f"toast collapsed to {toast.width()}x{toast.height()}"
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.ui
def test_toast_stale_button_cannot_answer(qapp):
    """A replaced banner's button that is still alive (its deleteLater not yet run)
    must not answer the prompt it was built for."""
    from qtpy.QtWidgets import QPushButton

    host, store, toast = _toast_rig()
    try:
        got_a = []
        a = Prompt("dev-1", "A?", kind=CONFIRM)
        b = Prompt("dev-1", "B?", kind=CONFIRM)
        store.add(a, got_a.append)
        toast.present(a)
        old_yes = next(w for w in toast.findChildren(QPushButton) if w.text() == "Yes")
        store.add(b)
        toast.present(b)

        old_yes.click()                                  # no event loop → not yet deleted
        assert got_a == [] and store.get(a.id) is not None
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.ui
def test_routine_arrival_does_not_preempt_critical(qapp):
    """offer(): a routine arrival never displaces a visible CRITICAL banner (it stays in
    the inbox); when the shown prompt resolves, the oldest still-open critical prompt
    comes back, and with none left the banner hides (an open routine one is NOT
    re-popped)."""
    host, store, toast = _toast_rig()
    try:
        c = Prompt("dev-1", "C?", kind=CONFIRM, severity="critical")
        a = Prompt("dev-2", "A?", kind=CONFIRM, severity="critical")
        b = Prompt("dev-3", "B?", kind=CONFIRM)
        store.add(c)
        assert toast.offer(c) is True
        store.add(a)
        assert toast.offer(a) is True                    # critical over critical: replaces
        assert toast._pid == a.id
        store.add(b)
        assert toast.offer(b) is False                   # routine never preempts critical
        assert toast._pid == a.id and toast.isVisible()
        assert store.get(b.id) is not None               # …B waits in the inbox

        store.resolve(a.id, True)
        assert toast._pid == c.id and toast.isVisible()  # the displaced critical comes back
        assert [w.text() for w in _visible_push_buttons(toast)] == ["Yes", "No"]

        store.resolve(c.id, True)
        assert toast.isHidden() and toast._pid is None   # routine B is not re-popped
        assert _visible_push_buttons(toast) == []
    finally:
        host.close()
        host.deleteLater()


# -- the control-surface verbs (dispatched against a real MainWindow) --------
@pytest.mark.ui
def test_device_prompt_verbs_dispatch_against_the_app(control_surface):
    import json
    from ferrodac.core.control import ControlError

    w, s = control_surface
    answered = []
    p = Prompt("dev-1", "Retract the arm?", kind=CONFIRM, severity="critical")
    w.interactions.add(p, answered.append)

    listing = s.dispatch("device.prompts", scope="read")
    json.dumps(listing)                                 # nothing non-JSON-able leaks
    assert [pr["id"] for pr in listing] == [p.id]
    assert listing[0]["kind"] == "confirm" and listing[0]["severity"] == "critical"

    # a wrong-TYPED answer to a confirm must be rejected, not passed to the driver (it would
    # read truthy and could drive hardware) — the request stays open
    with pytest.raises(ControlError):
        s.dispatch("device.respond", {"id": p.id, "answer": "no"}, scope="control")
    assert answered == [] and s.dispatch("device.prompts", scope="read") != []

    # caller is recorded on the provenance tag (answered by connector:<name>)
    res = s.dispatch("device.respond", {"id": p.id, "answer": True},
                     scope="control", caller="assistant")
    assert res == {"ok": True, "id": p.id, "answer": True}
    assert answered == [True]                            # the device callback fired
    assert s.dispatch("device.prompts", scope="read") == []   # closed

    # answering a gone/unknown request is an explicit error, not a silent no-op
    with pytest.raises(ControlError):
        s.dispatch("device.respond", {"id": p.id, "answer": True}, scope="control")

    # a provenance tag recorded the outcome (origin=device, immutable, WHO answered)
    tags = [m for m in w.dashboard.markers.all() if m.kind == "interaction"]
    assert tags and tags[-1].origin_kind == "device"
    assert tags[-1].payload.get("answer") is True
    assert tags[-1].payload.get("answered_by") == "connector:assistant"

    # an out-of-options choice answer is likewise rejected
    c = Prompt("dev-1", "Which detector?", kind=CHOICE, options=["FC", "SEM"])
    w.interactions.add(c, lambda a: None)
    with pytest.raises(ControlError):
        s.dispatch("device.respond", {"id": c.id, "answer": "TOF"}, scope="control")
    assert s.dispatch("device.respond", {"id": c.id, "answer": "FC"},
                      scope="control")["answer"] == "FC"


@pytest.mark.ui
def test_device_removal_withdraws_open_prompts(control_surface):
    """Removing a device retires its open requests through the app wiring
    (manager.device_removed → interactions.withdraw): the prompt leaves the inbox and its
    callback is NOT fired into the now-dead driver."""
    w, _s = control_surface
    called = []
    p = Prompt("gauge-uuid", "Retract the arm?", kind=CONFIRM, severity="critical")
    w.interactions.add(p, called.append)
    assert w.interactions.count() == 1

    w.manager.device_removed.emit(("gauge-uuid", "gauge-1"))   # what manager.remove() emits
    assert w.interactions.get(p.id) is None             # withdrawn from the inbox…
    assert called == []                                 # …without answering the dead driver


@pytest.mark.ui
def test_app_arrival_does_not_preempt_critical_toast(control_surface):
    """The app routes each arrival through RequestToast.offer: a routine request raised
    while a critical banner is up goes to the inbox, the banner keeps the critical one."""
    w, _s = control_surface
    crit = Prompt("gauge-uuid", "Vent the chamber?", kind=CONFIRM, severity="critical")
    routine = Prompt("gauge-uuid", "Log this run?", kind=CONFIRM)
    w.interactions.add(crit, lambda a: None)
    w.interactions.add(routine, lambda a: None)
    assert w._requests_toast._pid == crit.id
    assert w.interactions.get(routine.id) is not None


# -- a REAL localapi HTTP round-trip -----------------------------------------
# This test targets the TRANSPORT (auth + wire + the /command|/query envelope) with a
# minimal surface. The SHIPPING device.respond verb's own logic (per-kind coercion,
# first-responder-wins, and the connector-name provenance tag) is exercised on a real
# MainWindow in test_device_prompt_verbs_dispatch_against_the_app above.
def test_device_respond_over_localapi_roundtrip(qapp):
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("starlette")
    pytest.importorskip("uvicorn")

    from ferrodac.core.control import ControlError, ControlSurface
    from ferrodac.core.connectors import ConnectorRegistry
    from ferrodac.net.localapi import LocalApiServer
    from ferrodac.ui.interactions import PendingInteractions

    store = PendingInteractions()
    answered = []
    surface = ControlSurface()
    surface.query("device.prompts", lambda _p: store.to_list())

    def _respond(p):
        pid = str(p.get("id") or "")
        if store.get(pid) is None:
            raise ControlError("no open request")
        store.resolve(pid, p.get("answer"), by="connector")
        return {"ok": True, "id": pid, "answer": p.get("answer")}
    surface.register("device.respond", _respond, scope="control",
                     params={"id": {"type": "string", "required": True},
                             "answer": {"type": "any"}})

    p = Prompt("dev-1", "Retract the arm?", kind=CONFIRM)
    store.add(p, answered.append)

    tmp = tempfile.mkdtemp()
    reg = ConnectorRegistry(path=os.path.join(tmp, "connectors.json"))
    srv = LocalApiServer(surface, reg, port=0, version="test", config_dir=tmp)
    srv.start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        with httpx.Client(base_url=base, timeout=5.0) as c:
            pid = c.post("/pair", json={"name": "assistant", "scope": "control"}) \
                .json()["pairing_id"]
            reg.approve(pid, scope="control")
            tok = c.get(f"/pair/{pid}").json()["token"]
            h = {"Authorization": f"Bearer {tok}"}
            # the agent SEES the open request…
            listed = c.get("/query/device.prompts", headers=h).json()["result"]
            assert [pr["id"] for pr in listed] == [p.id]
            # …and answers it over the wire
            r = c.post("/command/device.respond",
                       json={"id": p.id, "answer": True}, headers=h)
            assert r.status_code == 200 and r.json()["result"]["answer"] is True
            assert answered == [True]                    # the device callback fired
            assert c.get("/query/device.prompts", headers=h).json()["result"] == []
    finally:
        srv.stop()


@pytest.mark.ui
def test_hub_prompt_relay_app_wiring(control_surface):
    """The app's hub-relay handlers (§7.3): a VIEWER injects a remote prompt + relays the
    answer with NO local provenance tag (the owner records it); an AGENT resolves a prompt a
    viewer answered (driver callback + provenance tag + close broadcast); raising a device
    prompt publishes it to the hub."""
    import types

    w, _s = control_surface

    class _FakeHub:
        actor = "viewer-a"

        def __init__(self):
            self.published, self.closed, self.responded = [], [], []

        def publish_prompt(self, p):
            self.published.append(p)

        def close_prompt(self, pid, answer_text="", by=""):
            self.closed.append((pid, answer_text, by))

        def respond_remote_prompt(self, pid, answer, by=""):
            self.responded.append((pid, answer, by))

        def disconnect(self):
            pass                                    # MainWindow.closeEvent calls this

    w.hub = _FakeHub()

    def _interaction_tags():
        return [m for m in w.dashboard.markers.all() if m.kind == "interaction"]

    # AGENT: raising a device prompt mirrors it to the hub
    p = Prompt("dev-x", "Retract the arm?", kind=CONFIRM)
    w._on_device_prompt(p, lambda a: None)
    assert w.hub.published == [p]

    # BOTH ROLES: our own published prompt echoed back to our OWN viewer stream must be IGNORED
    # (not marked remote) — else answering it locally would skip its tag + close broadcast.
    echo = types.SimpleNamespace(
        id=p.id, device_uuid="dev-x", question=p.question, kind="confirm", title="",
        options=[], severity="info", timeout=0.0, on_timeout="stay", created=0.0)
    w._on_remote_prompt_opened(echo)
    assert p.id not in w._remote_prompt_ids            # our own prompt is not treated as remote

    # VIEWER: a remote prompt injects into the inbox; answering relays it and does NOT
    # drop a local provenance tag (the owning agent owns that record).
    wire = types.SimpleNamespace(
        id="rp-1", device_uuid="lsc-uuid", question="Vent?", kind="confirm", title="",
        options=[], severity="warn", timeout=0.0, on_timeout="stay", created=0.0)
    n_before = len(_interaction_tags())
    w._on_remote_prompt_opened(wire)
    assert w.interactions.get("rp-1") is not None
    assert w.interactions.resolve("rp-1", True, by="operator") is True
    assert w.hub.responded == [("rp-1", True, "viewer-a")]        # answer relayed to the owner
    assert len(_interaction_tags()) == n_before                   # NO local provenance tag

    # a remote CLOSE (owner resolved it) withdraws it from the viewer inbox
    w._on_remote_prompt_opened(types.SimpleNamespace(
        id="rp-2", device_uuid="lsc", question="?", kind="confirm", title="",
        options=[], severity="info", timeout=0.0, on_timeout="stay", created=0.0))
    assert w.interactions.get("rp-2") is not None
    w._on_remote_prompt_closed("rp-2")
    assert w.interactions.get("rp-2") is None

    # AGENT: a viewer answered OUR prompt → resolve locally (driver cb + provenance tag +
    # a close broadcast so every surface withdraws).
    answered = []
    q = Prompt("dev-x", "Proceed?", kind=CONFIRM)
    w.interactions.add(q, answered.append)
    w._on_agent_prompt_answered(q.id, True, "viewer-b")
    assert answered == [True]                                     # the driver callback fired
    assert (q.id, "Yes", "hub:viewer-b") in w.hub.closed          # resolution broadcast
    assert any(t.payload.get("prompt_id") == q.id for t in _interaction_tags())

    # DEVICE REMOVED: the agent also CLOSES the device's open prompts on the hub, so viewers
    # don't keep ghost cards (not just a local withdraw).
    w.hub.closed.clear()
    r = Prompt("gauge-uuid", "?", kind=CONFIRM)
    w._on_device_prompt(r, lambda a: None)
    w._on_device_removed(("gauge-uuid", "gauge-1"))
    assert any(c[0] == r.id for c in w.hub.closed)                # closed on the hub

    # DISCONNECT: remote prompt cards are retired (not left dead + clickable-but-no-op).
    w._on_remote_prompt_opened(types.SimpleNamespace(
        id="rp-3", device_uuid="x", question="?", kind="confirm", title="",
        options=[], severity="info", timeout=0.0, on_timeout="stay", created=0.0))
    assert w.interactions.get("rp-3") is not None
    w._retire_remote_prompts()                                   # link dropped
    assert w.interactions.get("rp-3") is None and not w._remote_prompt_ids


class _RelayFakeHub:
    """The prompt-relay face of HubController, for driving the app handlers directly."""
    actor = "viewer-a"

    def __init__(self, roles=(True, True)):
        self.roles = roles                          # (agent, viewer) — like the real property
        self.connected = True
        self.read_tier = None                       # _reconcile_prefetcher reads these
        self.video_backfill = None
        self.published, self.closed, self.responded = [], [], []

    def hub_sources(self):
        return []                                   # dashboard.refresh_ports reads it

    def publish_prompt(self, p):
        self.published.append(p)

    def close_prompt(self, pid, answer_text="", by=""):
        self.closed.append((pid, answer_text, by))

    def respond_remote_prompt(self, pid, answer, by=""):
        self.responded.append((pid, answer, by))

    def disconnect(self):
        pass                                        # MainWindow.closeEvent calls this


def _wire(pid, device="lsc-uuid", question="Vent?"):
    import types
    return types.SimpleNamespace(
        id=pid, device_uuid=device, question=question, kind="confirm", title="",
        options=[], severity="warn", timeout=0.0, on_timeout="stay", created=0.0)


@pytest.mark.ui
def test_hub_reconnect_republishes_local_prompts_only(control_surface):
    """DEFERRED §7.3 item 1, app side: a hub (re)connection re-publishes the app's
    still-open LOCAL prompts (so a joining/rejoining viewer sees them) through the one
    hook every connect path shares (_on_hub_connection). CRITICAL SEAM: a hub-INJECTED
    (remote) prompt sitting in the same store must NOT be re-published — that would
    echo another agent's prompt back to the hub as ours."""
    w, _s = control_surface
    w.hub = _RelayFakeHub()

    local = Prompt("dev-x", "Retract the arm?", kind=CONFIRM)
    w._on_device_prompt(local, lambda a: None)          # published once on raise
    w._on_remote_prompt_opened(_wire("rp-echo"))        # a remote one shares the store
    assert w.interactions.get("rp-echo") is not None
    w.hub.published.clear()

    w._on_hub_connection(True)                          # the (re)connect hook
    assert [p.id for p in w.hub.published] == [local.id]   # ours, and ONLY ours

    # and a disconnect still retires the remote card through the same hook
    w._on_hub_connection(False)
    assert w.interactions.get("rp-echo") is None
    assert w.interactions.get(local.id) is not None     # a LOCAL prompt survives offline


@pytest.mark.ui
def test_remote_prompt_answer_ack_flow(control_surface):
    """DEFERRED §7.3 item 2, app side: a viewer's relayed answer is only *settled* on the
    RespondPrompt Ack. ok=True → card stays gone; no Ack (None: hub unreachable) → the
    answer went nowhere, so the card is RESTORED (same relay callback, answerable again);
    ok=False (hub says the prompt is gone) → no ghost card, just the failure notice; and
    a close that raced in front of a late no-Ack wins (no resurrection)."""
    w, _s = control_surface
    w.hub = _RelayFakeHub(roles=(False, True))          # viewer-only client

    # delivered: nothing comes back, stash is clean
    w._on_remote_prompt_opened(_wire("rp-1"))
    assert w.interactions.resolve("rp-1", True, by="operator") is True
    assert w.hub.responded == [("rp-1", True, "viewer-a")]
    assert "rp-1" in w._inflight_remote_answers          # awaiting the Ack
    w._on_remote_prompt_ack("rp-1", True, "")
    assert w.interactions.get("rp-1") is None and not w._inflight_remote_answers

    # no Ack (hub unreachable): the card comes back, marked remote, answerable again
    w._on_remote_prompt_opened(_wire("rp-2"))
    w.interactions.resolve("rp-2", True, by="operator")
    assert w.interactions.get("rp-2") is None            # optimistic clear…
    w._on_remote_prompt_ack("rp-2", None, "hub unreachable")
    assert w.interactions.get("rp-2") is not None        # …restored on the failed relay
    assert "rp-2" in w._remote_prompt_ids                # still a REMOTE card (no local tag)
    w.interactions.resolve("rp-2", False, by="operator") # the retry relays again
    assert w.hub.responded[-1] == ("rp-2", False, "viewer-a")

    # hub REJECTED it (prompt gone — answered elsewhere / owner offline): no ghost card
    w._on_remote_prompt_ack("rp-2", False, "no such open prompt (already answered?)")
    assert w.interactions.get("rp-2") is None and not w._inflight_remote_answers

    # a close racing ahead of a late no-Ack must win — never resurrect a closed prompt
    w._on_remote_prompt_opened(_wire("rp-3"))
    w.interactions.resolve("rp-3", True, by="operator")
    w._on_remote_prompt_closed("rp-3")                   # owner's close lands first
    w._on_remote_prompt_ack("rp-3", None, "deadline exceeded")
    assert w.interactions.get("rp-3") is None            # stays closed

    # relay fully gone (not a viewer anymore) → no restore either, just the notice
    w.hub.roles = (False, False)
    w._on_remote_prompt_opened(_wire("rp-4"))
    w.interactions.resolve("rp-4", True, by="operator")
    w._on_remote_prompt_ack("rp-4", None, "not connected to the hub")
    assert w.interactions.get("rp-4") is None
