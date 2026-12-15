"""HubAgent — publish local devices + their readings to a hub.

Runs grpc.aio in its own thread (the app owns the Qt loop); the public methods
are called from the GUI thread and marshal onto the agent loop. Reconnects with
backoff and re-announces its devices on every (re)connect, so the hub's view
self-heals. The agent dials *out* — egress only.

The out-stream is fed through a bounded ``_Uplink``: when the Session stream
stalls (HTTP/2 flow control on a slow link), the oldest live readings are dropped
instead of piling up in RAM, while control messages are never dropped.

Remote operations from the hub (Command, Configure, AddDevice, RemoveDevice) run in
lanes, not inline in the Session reader: one lane per device for commands and
configures, one shared lane for device additions/removals. A slow write therefore
holds up only later operations on the same device (which stay in order); other
devices, frame demand and prompt answers go on. Each message carries the hub's Ack
timeout (``ttl_ms``): one still queued when it can no longer be acked in time is
acked 'NOT applied' and never run, and the time it has left goes with a command or
configure into the device's own lane (the ``ttl`` its callback receives).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid as _uuid
from collections import deque

from ferrodac_contract.v1 import data_plane_pb2 as pb
from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

from ..core.interaction import NO_ANSWER, TRIGGER
from . import CONTRACT_VERSION, call_soon_safe, convert, watch_connectivity
from .session import ReconnectingClient

log = logging.getLogger("hub.agent")

# A remote operation's time to live when the hub sent none (ttl_ms = 0: an older hub);
# the hub's own Ack timeout.
_DEFAULT_TTL_S = 10.0
# Kept back from the TTL for the Ack's trip to the hub: an operation not started
# within TTL - margin of its arrival is dropped, so its 'NOT applied' Ack still
# reaches the hub before the hub gives up on it.
_ACK_MARGIN_S = 1.5
# The lane of the device lifecycle operations (AddDevice / RemoveDevice); no device
# uuid can collide with it.
_LIFECYCLE_LANE = "\0lifecycle"
# The Ack detail of an operation dropped because its deadline passed in the lane.
_EXPIRED_DETAIL = ("expired on the agent before it could run (queued behind a slow "
                   "operation on this device) — NOT applied")


# A hub id a prompt was re-asked away from (reissue_prompt) still names that prompt for
# an answer already queued at the hub before its close: the newest few per prompt.
_RETIRED_KEEP = 32
# The longest answerer label (PromptResponse.by) handed on: any hub client sets it, and
# it travels into the status line, the log, the provenance tag and every close.
_MAX_BY = 120


def _with_id(wire, prompt_id: str):
    """A copy of a pb.WirePrompt under another id (the published one is never mutated:
    a queued message may still hold it)."""
    out = type(wire)()
    out.CopyFrom(wire)
    out.id = prompt_id
    return out


class _Uplink:
    """The agent's bounded out-queue to the hub (loop-confined: ``put`` and ``get``
    both run on the agent's asyncio loop — ``_safe_put`` is reached via
    call_soon_threadsafe — so it needs no lock).

    Mirrors the bus conflate lane (bus.py) that feeds it, which this queue used to
    undo by being unbounded (209 MB in 8 s with raw frames when the stream stalled):

    - Control messages (announce, retire, ack, prompt, …) go to their own FIFO and
      are NEVER dropped; ``get`` serves them first, so they overtake queued readings.
    - ``readings`` messages are kept in order and, while the backlog exceeds
      ``max_readings`` readings or ``max_bytes`` serialized bytes, the OLDEST batch
      is dropped (counted in ``dropped``). The newest batch always survives, even if
      it alone exceeds a cap. Only the live view loses samples: durability is not
      this stream's job (recorded data reaches the hub through the store sync).
    - ``put(None)`` closes it: once the control FIFO is drained ``get`` returns None
      (the out generator's end), dropping any readings still queued.
    """

    def __init__(self, max_readings: int = 50_000, max_bytes: int = 32 << 20):
        self._max_readings = max_readings
        self._max_bytes = max_bytes
        self._ctrl: deque = deque()            # control messages, never dropped
        self._data: deque = deque()            # (msg, n_readings, n_bytes), oldest first
        self._readings = 0                     # readings queued in _data
        self._bytes = 0                        # serialized bytes queued in _data
        self.dropped = 0                       # readings dropped (oldest-first)
        self._closed = False
        self._warned = False                   # drop-warning latch (once per episode)
        self._wake = asyncio.Event()

    def put(self, msg) -> None:
        if msg is None:
            self._closed = True
        elif msg.WhichOneof("msg") == "readings":
            n, nbytes = len(msg.readings.readings), msg.ByteSize()
            self._data.append((msg, n, nbytes))
            self._readings += n
            self._bytes += nbytes
            while len(self._data) > 1 and (self._readings > self._max_readings
                                           or self._bytes > self._max_bytes):
                _, n, nbytes = self._data.popleft()
                self._readings -= n
                self._bytes -= nbytes
                self.dropped += n
                if not self._warned:
                    self._warned = True
                    log.warning("hub uplink backlog: dropping the oldest live readings "
                                "(%d readings / %d bytes queued) — the link cannot "
                                "keep up (live view only; recorded data syncs "
                                "separately)",
                                self._readings, self._bytes)
        else:
            self._ctrl.append(msg)
        self._wake.set()

    async def get(self):
        while True:
            if self._ctrl:
                return self._ctrl.popleft()
            if self._closed:
                return None
            if self._data:
                msg, n, nbytes = self._data.popleft()
                self._readings -= n
                self._bytes -= nbytes
                if (self._warned and self._readings < self._max_readings // 2
                        and self._bytes < self._max_bytes // 2):
                    self._warned = False
                    log.info("hub uplink backlog cleared (%d live readings dropped "
                             "so far)", self.dropped)
                return msg
            self._wake.clear()
            await self._wake.wait()


class HubAgent(ReconnectingClient):
    _thread_name = "hub-agent"
    _disconnect_label = "hub"

    def __init__(self, addr: str, agent_id: str = "ferrodac", on_state=None,
                 on_frame_demand=None, on_command=None, on_configure=None,
                 on_add_device=None, on_remove_device=None, on_prompt_response=None,
                 clock=time.monotonic):
        super().__init__(addr, on_state)       # thread / loop / stop / reconnect FSM
        self._agent_id = agent_id
        self._clock = clock                    # deadlines of the queued operations
        # The current session's operation lanes (loop-confined): lane key (a device
        # uuid, or _LIFECYCLE_LANE) -> asyncio.Queue of (kind, msg, deadline), and the
        # task draining it. A lane and its task exist only while it has work.
        self._lanes: dict = {}
        self._lane_tasks: dict = {}
        self._outq: "_Uplink | None" = None
        self._lock = threading.Lock()
        self._devices: dict = {}               # uuid -> pb.DeviceDescriptor
        self._id2uuid: dict = {}               # device-id (instance_id OR data_id) -> uuid
        # §7.3 open-prompt mirror: id -> pb.WirePrompt for every prompt WE published
        # that has not been closed. Replayed by _outgen on every (re)connect — the hub
        # closes an agent's prompts when its session drops, so without the replay a
        # network blip / hub restart left viewers blind to still-open prompts. Only
        # ever fed by publish_prompt (the app publishes LOCAL prompts only), so a
        # remote-injected prompt can never echo back through here.
        # Keyed by the LOCAL prompt id (the app's store, the driver, the provenance
        # tag); the wire carries the HUB id, which differs only after reissue_prompt
        # asked the question again under a new id (a refused answer, G12).
        self._open_prompts: dict = {}
        # local prompt id -> deque of the hub ids it was re-asked AWAY from (the newest
        # _RETIRED_KEEP): an answer queued at the hub under one of them before its close
        # still reaches us, and is for this prompt (see _local_prompt_id).
        self._retired_prompt_ids: dict = {}
        # (uuid, source_id, active) — viewers started/stopped watching a camera
        # (§9). Called on the AGENT's asyncio thread; the wirer marshals.
        self._on_frame_demand = on_frame_demand
        # control (§5.3): (device_uuid, sink_id, value, *, ttl) -> (ok: bool, detail).
        # Runs the local device write; called off the agent loop (may block on I/O).
        # ttl: seconds left to START the write (the device lane drops it after that).
        self._on_command = on_command
        # configure (§5.3): (device_uuid, action, *args, ttl) -> (ok, detail), where
        # action is "option"/(key,value), "rate"/(hz,) or "rename"/(name,); ttl as for
        # on_command (a keyword argument). Off-loop too.
        self._on_configure = on_configure
        # remote device addition: (instance_id) -> (ok, detail). Onboards a local
        # available device on request from another client. Off the agent loop.
        self._on_add_device = on_add_device
        # remote device removal: (instance_id) -> (ok, detail). Retires a local active
        # device on request from another client (reverse of add). Off the agent loop.
        self._on_remove_device = on_remove_device
        # interaction §7.3: a viewer answered one of THIS agent's prompts →
        # (prompt_id, answer, by). The wirer resolves it in the local store (→ the
        # driver's on_response → RESPOND to the device). first-responder-wins in the store.
        self._on_prompt_response = on_prompt_response
        self.demanded_frames: set = set()      # {(uuid, source_id)} currently watched
        # instance_ids set_devices could not convert last time (logged once per episode)
        self._unconvertible: set = set()

    def _on_loop_created(self, loop) -> None:
        self._outq = _Uplink()                 # so _send has an uplink before session 1

    def _do_stop(self) -> None:
        super()._do_stop()                     # set the stop event…
        if self._outq is not None:
            self._outq.put(None)               # …and unblock the out generator

    # -- public API (any thread) --------------------------------------------
    def announce(self, descriptor) -> None:
        self._announce_proto(convert.descriptor_to_proto(descriptor))

    def _announce_proto(self, pd) -> None:
        with self._lock:
            self._devices[pd.uuid] = pd
            # Readings are stamped with the device's *data_id* (= uuid once
            # onboarded, else the instance_id), not necessarily the instance_id —
            # so register both forms, mapping to the wire uuid.
            self._id2uuid[pd.instance_id] = pd.uuid
            self._id2uuid[pd.uuid] = pd.uuid
        self._send(pb.AgentMessage(announce=pd))

    def retire(self, key: str) -> None:
        """Retire by instance_id or uuid."""
        with self._lock:
            uuid = self._id2uuid.pop(key, key)
            self._devices.pop(uuid, None)
            for inst, u in list(self._id2uuid.items()):
                if u == uuid:
                    self._id2uuid.pop(inst, None)
        self._send(pb.AgentMessage(retire=pb.Retire(device_uuid=uuid)))

    def set_devices(self, descriptors, available=()) -> None:
        """Reconcile the published set. ACTIVE devices announce as-is; AVAILABLE
        devices (advertised for remote addition) are tagged `available` + `agent_id`
        with a synthetic uuid, so another client can see and onboard them. Announce
        new, retire vanished — one call carries the whole current picture. A
        descriptor that cannot be converted (e.g. a malformed sink schema) is logged
        once per episode and skipped, so the others still announce; one announced
        earlier is then retired like a vanished device."""
        wanted = {}
        failed = set()
        for avail, group in ((False, descriptors), (True, available)):
            for d in group:
                try:
                    pd = convert.descriptor_to_proto(d, available=avail,
                                                     agent_id=self._agent_id)
                except Exception:              # noqa: BLE001 — isolate the bad device
                    iid = getattr(d, "instance_id", "?")
                    failed.add(iid)
                    if iid not in self._unconvertible:
                        log.exception("cannot announce device %s to the hub; "
                                      "skipping it", iid)
                    continue
                wanted[pd.uuid] = pd
        self._unconvertible = failed
        with self._lock:
            current = dict(self._devices)
        for uuid in set(current) - set(wanted):
            self.retire(uuid)
        for uuid, pd in wanted.items():
            prev = current.get(uuid)
            if prev is None or prev != pd:      # announce only NEW or genuinely
                self._announce_proto(pd)        # CHANGED descriptors — an unchanged
            #   set was re-broadcast to every viewer on each active_changed (fired
            #   ~2 s by a single device's flapping sink readback → whole-catalog churn)

    def feed(self, readings) -> None:
        """Publish a batch of app Readings. r.device is the device's data_id
        (= uuid once onboarded), resolved to the wire uuid via _id2uuid."""
        with self._lock:
            i2u = dict(self._id2uuid)
        out = [convert.reading_to_proto(r, i2u[r.device])
               for r in readings if r.device in i2u]
        if out:
            self._send(pb.AgentMessage(readings=pb.ReadingBatch(readings=out)))

    # -- internals -----------------------------------------------------------
    def _send(self, msg) -> None:
        call_soon_safe(self._loop, self._safe_put, msg)

    def _safe_put(self, msg) -> None:
        try:
            self._outq.put(msg)
        except Exception:
            pass

    async def _run_session(self, ch) -> None:
        # A FRESH uplink per session: readings that piled up while offline die with
        # the old one (they're the live view only — durability is the store sync),
        # and a half-cancelled previous generator can never steal from the new one.
        self._outq = _Uplink()
        # report the REAL link from the channel state, not from the outgoing
        # generator running (which fires even when the hub is down)
        watcher = asyncio.ensure_future(
            watch_connectivity(ch, self._addr, self._notify))
        try:
            call = rpc.IngestStub(ch).Session(self._outgen())
            # raced against stop: a call blocked on an unresponsive hub is cancelled
            # at once instead of holding stop() (and the GUI's disconnect) up
            await self._pump_until_stopped(call, self._pump(call))
        finally:
            self.demanded_frames.clear()       # a reconnect re-sends active demand
            # This session's queued and running operations die with it (a stop
            # cancels one in flight too): the hub fails their pending requests
            # ('client disconnected') when the session drops.
            for task in self._lane_tasks.values():
                task.cancel()
            self._lane_tasks.clear()
            self._lanes.clear()
            watcher.cancel()

    async def _pump(self, call) -> None:
        """Dispatch the hub's messages on one Session call until it ends."""
        async for hub_msg in call:
            which = hub_msg.WhichOneof("msg")
            if which == "frame_demand":
                fd = hub_msg.frame_demand
                ref = (fd.device_uuid, fd.source_id)
                if fd.active:
                    self.demanded_frames.add(ref)
                else:
                    self.demanded_frames.discard(ref)
                if self._on_frame_demand is not None:
                    try:
                        self._on_frame_demand(fd.device_uuid, fd.source_id,
                                              fd.active)
                    except Exception:          # noqa: BLE001 — a bad callback
                        log.debug("frame-demand callback failed",
                                  exc_info=True)
            elif which in ("command", "configure"):
                msg = getattr(hub_msg, which)        # its device's lane: ordered there,
                self._enqueue(msg.device_uuid, which, msg)   # never blocks the rest
            elif which in ("add_device", "remove_device"):
                self._enqueue(_LIFECYCLE_LANE, which, getattr(hub_msg, which))
            elif which == "prompt_response":
                self._handle_prompt_response(hub_msg.prompt_response)
            # welcome: nothing to do

    # -- operation lanes (loop-confined: only ever touched on the agent loop) -
    def _enqueue(self, lane: str, kind: str, msg) -> None:
        """Queue a hub operation on its lane with its deadline: its TTL (the hub's
        ttl_ms, or _DEFAULT_TTL_S from an older hub) less _ACK_MARGIN_S, from now.
        Starts the lane's task unless one is already draining it."""
        ttl = msg.ttl_ms / 1000 or _DEFAULT_TTL_S
        deadline = self._clock() + max(0.0, ttl - _ACK_MARGIN_S)
        q = self._lanes.get(lane)
        if q is None:
            q = self._lanes[lane] = asyncio.Queue()
        q.put_nowait((kind, msg, deadline))
        task = self._lane_tasks.get(lane)
        if task is None or task.done():
            self._lane_tasks[lane] = asyncio.ensure_future(self._run_lane(lane, q))

    async def _run_lane(self, lane: str, q: "asyncio.Queue") -> None:
        """Run one lane's operations in arrival order until it is empty, then forget
        the lane (no await between the empty check and that, so an _enqueue cannot
        slip in between). One whose deadline has passed is acked 'NOT applied' and
        not run: the hub is about to report it unacknowledged, so it must not apply."""
        while True:
            try:
                kind, msg, deadline = q.get_nowait()
            except asyncio.QueueEmpty:
                if self._lanes.get(lane) is q:
                    del self._lanes[lane]
                    self._lane_tasks.pop(lane, None)
                return
            if self._clock() > deadline:
                log.warning("hub %s %s expired before it could run — not applied",
                            kind, msg.request_id)
                self._send(pb.AgentMessage(ack=pb.Ack(
                    request_id=msg.request_id, ok=False, detail=_EXPIRED_DETAIL)))
                continue
            try:
                if kind == "command":
                    await self._handle_command(msg, deadline)
                elif kind == "configure":
                    await self._handle_configure(msg, deadline)
                elif kind == "add_device":
                    await self._handle_add_device(msg)
                else:
                    await self._handle_remove_device(msg)
            except Exception:                  # noqa: BLE001 — keep the lane going
                log.exception("hub %s %s failed", kind, msg.request_id)

    def _ttl_left(self, deadline: float) -> float:
        """Seconds left until ``deadline`` (the ttl handed to the device lane)."""
        return max(0.0, deadline - self._clock())

    async def _handle_command(self, cmd, deadline: float) -> None:
        """Execute a hub command on the local device and Ack the result (§5.3). The
        write may BLOCK on device I/O, so it runs off the agent loop (a physicist's
        control must never stall the session). on_command gets ``ttl``, the time left
        until ``deadline``: the device lane does not start the write after that. The
        actual effect is captured by the sink's readback source (§7.5), not this Ack —
        the Ack reports acceptance."""
        value = self._command_value(cmd)
        ok, detail = False, "no command handler on this agent"
        if self._on_command is not None:
            try:
                ok, detail = await asyncio.to_thread(
                    self._on_command, cmd.device_uuid, cmd.sink_id, value,
                    ttl=self._ttl_left(deadline))
            except Exception as exc:           # noqa: BLE001 — surface it in the Ack
                ok, detail = False, str(exc)
        self._send(pb.AgentMessage(ack=pb.Ack(
            request_id=cmd.request_id, ok=bool(ok), detail=str(detail or ""))))

    def _handle_prompt_response(self, pr) -> None:
        """A viewer answered one of THIS agent's prompts (§7.3) → hand the answer to the
        wirer, which resolves it in the local store (→ the driver's on_response → RESPOND to
        the device). first-responder-wins is arbitrated there; an answer for a gone prompt
        no-ops. Runs on the agent loop — the callback marshals to the GUI thread.

        The answer is handed on as it came, never guessed (G12): boolean → a bool, text →
        a str, a bare trigger → TRIGGER, no value → NO_ANSWER. The store checks it against
        the prompt's kind (core.interaction.coerce_answer) and refuses what does not fit;
        nothing here turns into True. ``by`` is cut to _MAX_BY characters.

        The hub id is mapped back to the local prompt id (_local_prompt_id), also when it
        is one the prompt was re-asked away from (reissue_prompt): the hub acked such an
        answer to its viewer before the close reached it, and it answers the same, still
        open question, so it is checked and counted like any other (first responder
        wins) — never dropped unseen."""
        if self._on_prompt_response is None:
            return
        which = pr.WhichOneof("value")
        if which == "boolean":
            answer = pr.boolean
        elif which == "text":
            answer = pr.text
        elif which == "trigger" and pr.trigger:
            answer = TRIGGER                       # the wire's acknowledge; typed in the store
        else:
            answer = NO_ANSWER                     # refused in the store, never read as True
        by = pr.by if len(pr.by) <= _MAX_BY else pr.by[:_MAX_BY - 1] + "…"
        with self._lock:
            pid, retired = self._local_prompt_id(pr.id)
        if retired:
            log.info("hub answer to %s, an earlier id of prompt %s (asked again since), "
                     "taken for that prompt", pr.id, pid)
        try:
            self._on_prompt_response(pid, answer, by)
        except Exception:                          # noqa: BLE001 — a bad callback ≠ break session
            log.debug("prompt-response callback failed", exc_info=True)

    def _local_prompt_id(self, hub_id: str) -> tuple:
        """``(local id, retired)`` for a hub prompt id (caller holds ``_lock``): the open
        prompt it is the current hub id of; or the one it was re-asked away from
        (``retired`` True: the original id, or one of the newest _RETIRED_KEEP later
        ones). An id the mirror does not know passes through unchanged: a closed
        prompt's, which the store no-ops on."""
        wire = self._open_prompts.get(hub_id)
        if wire is not None:                       # a local id: current, or re-asked away
            return hub_id, wire.id != hub_id
        for local_id, w in self._open_prompts.items():
            if w.id == hub_id:
                return local_id, False
        for local_id, ids in self._retired_prompt_ids.items():
            if hub_id in ids:
                return local_id, True
        return hub_id, False

    # -- interaction prompts (§7.3): mirror opens/closes to the hub -----------
    def publish_prompt(self, wire) -> None:
        """Mirror an OPEN device prompt (a pb.WirePrompt) up to the hub so viewers see it.
        Also recorded in the open-prompt mirror, which _outgen replays on every
        (re)connect — so a prompt published while offline / before the first session
        still reaches the hub, and a reconnect re-opens what the hub closed. ``wire.id``
        is the local id; a re-issued prompt goes out under its current hub id."""
        local_id = wire.id
        with self._lock:
            known = self._open_prompts.get(local_id)
            if known is not None and known.id != local_id:
                wire = _with_id(wire, known.id)    # re-issued: keep its new hub id
            self._open_prompts[local_id] = wire
        self._send_prompt_opened(wire)

    def close_prompt(self, prompt_id: str, answer_text: str = "", by: str = "") -> None:
        """Mirror a prompt RESOLUTION up to the hub → every viewer withdraws it. Drops
        it from the replay mirror too, so a prompt resolved while offline is never
        resurrected on the next (re)connect. ``prompt_id`` is the local id; the close
        names the id the hub knows it by."""
        with self._lock:
            wire = self._open_prompts.pop(str(prompt_id), None)
            self._retired_prompt_ids.pop(str(prompt_id), None)
        self._send_prompt_closed(wire.id if wire is not None else str(prompt_id),
                                 answer_text, by)

    def reissue_prompt(self, prompt_id: str, answer_text: str = "", by: str = ""):
        """Ask an open prompt's question again under a NEW hub id (G12), after the app
        refused a viewer's answer to it. The hub acked that answer as soon as it queued
        it and has no way to carry a refusal back, so the agent closes the prompt on the
        hub (``answer_text`` says why, e.g. "refused: <reason>") and opens the same
        question under a new id: every viewer, a 1.4.0 one included, withdraws the card
        and gets it back. An answer to the old id that reaches the hub after the close is
        refused there (ok=false); one it had queued already still reaches us and counts
        for this prompt (see _local_prompt_id). Locally nothing changes: the store, the
        driver and the provenance tag keep ``prompt_id``. Returns the new hub id, or None
        when this agent never published the prompt. (The app paces re-asks:
        ui.interactions.HubReasks.)"""
        local_id = str(prompt_id)
        with self._lock:
            old = self._open_prompts.get(local_id)
            if old is None:
                return None
            new = _with_id(old, _uuid.uuid4().hex)
            self._open_prompts[local_id] = new
            if old.id != local_id:                 # the local id itself is always known
                self._retired_prompt_ids.setdefault(
                    local_id, deque(maxlen=_RETIRED_KEEP)).append(old.id)
        self._send_prompt_closed(old.id, answer_text, by)
        self._send_prompt_opened(new)
        return new.id

    def _send_prompt_opened(self, wire) -> None:
        self._send(pb.AgentMessage(prompt=pb.PromptEvent(opened=wire)))

    def _send_prompt_closed(self, hub_id: str, answer_text="", by="") -> None:
        self._send(pb.AgentMessage(prompt=pb.PromptEvent(closed=pb.PromptClosed(
            id=str(hub_id), answer_text=str(answer_text), by=str(by)))))

    @staticmethod
    def _command_value(cmd):
        """The value the viewer set, unwrapped from the proto oneof. A `trigger`
        (ACTION sink) carries no value → None."""
        which = cmd.WhichOneof("value")
        if which == "scalar":
            return cmd.scalar
        if which == "boolean":
            return cmd.boolean
        if which == "text":
            return cmd.text
        return None                            # trigger (ACTION) or unset

    async def _handle_configure(self, cfg, deadline: float) -> None:
        """Apply a hub Configure (option/rate/rename) to the local device and Ack
        (§5.3); on_configure gets ``ttl`` like on_command. The new state returns to the
        viewer on the re-announced descriptor."""
        action, args = self._configure_action(cfg)
        ok, detail = False, "no configure handler on this agent"
        if action is None:
            ok, detail = False, "empty configure action"
        elif self._on_configure is not None:
            try:
                ok, detail = await asyncio.to_thread(
                    self._on_configure, cfg.device_uuid, action, *args,
                    ttl=self._ttl_left(deadline))
            except Exception as exc:           # noqa: BLE001 — surface it in the Ack
                ok, detail = False, str(exc)
        self._send(pb.AgentMessage(ack=pb.Ack(
            request_id=cfg.request_id, ok=bool(ok), detail=str(detail or ""))))

    async def _handle_add_device(self, msg) -> None:
        """Another client asked us to onboard one of our AVAILABLE devices → run the
        local add and Ack. The device then re-announces as active on its own."""
        ok, detail = False, "no add-device handler on this agent"
        if self._on_add_device is not None:
            try:
                ok, detail = await asyncio.to_thread(self._on_add_device,
                                                     msg.instance_id)
            except Exception as exc:           # noqa: BLE001 — surface it in the Ack
                ok, detail = False, str(exc)
        self._send(pb.AgentMessage(ack=pb.Ack(
            request_id=msg.request_id, ok=bool(ok), detail=str(detail or ""))))

    async def _handle_remove_device(self, msg) -> None:
        """Another client asked us to retire one of our ACTIVE devices → run the local
        remove and Ack. The device then drops from the catalog. Reverse of add-device."""
        ok, detail = False, "no remove-device handler on this agent"
        if self._on_remove_device is not None:
            try:
                ok, detail = await asyncio.to_thread(self._on_remove_device,
                                                     msg.instance_id)
            except Exception as exc:           # noqa: BLE001 — surface it in the Ack
                ok, detail = False, str(exc)
        self._send(pb.AgentMessage(ack=pb.Ack(
            request_id=msg.request_id, ok=bool(ok), detail=str(detail or ""))))

    @staticmethod
    def _configure_action(cfg):
        which = cfg.WhichOneof("action")
        if which == "option":
            return "option", (cfg.option.key, cfg.option.value)
        if which == "rate_hz":
            return "rate", (cfg.rate_hz,)
        if which == "rename":
            return "rename", (cfg.rename,)
        return None, ()

    async def _outgen(self):
        outq = self._outq                      # pin THIS session's queue (a late-
        #                                        cancelled generator must not read
        #                                        a successor session's queue)
        yield pb.AgentMessage(hello=pb.Hello(
            agent_id=self._agent_id, contract_version=CONTRACT_VERSION))
        with self._lock:
            descs = list(self._devices.values())
            prompts = list(self._open_prompts.values())
        for d in descs:                        # (re)announce on every (re)connect
            yield pb.AgentMessage(announce=d)
        for w in prompts:                      # …and re-open still-open prompts (§7.3):
            #                                    the hub closed them when the previous
            #                                    session dropped; viewers re-inject
            #                                    idempotently (dedup by id).
            yield pb.AgentMessage(prompt=pb.PromptEvent(opened=w))
        while True:                            # link state comes from watch_connectivity
            msg = await outq.get()
            if msg is None or self._stop.is_set():
                break
            yield msg
