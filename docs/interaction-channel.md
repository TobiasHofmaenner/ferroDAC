# The interaction channel — device→app→device requests

A complex device sometimes needs to **ask the operator something mid-workflow and
get an answer back before it proceeds** — "Have you retracted the arm? [Yes]/[No]",
"Which detector is installed? [FC]/[SEM]", "Enter the sample id". This document
describes the primitive that carries that exchange, and why it is first-class.

## Why it isn't source / sink / tag

ferroDAC already has three device↔app primitives, and this is genuinely a fourth:

| primitive | direction | who starts it | correlated answer? |
|-----------|-----------|---------------|--------------------|
| **source** | device→app | device | no (fire-and-forget data) |
| **sink** | app→device | **operator** | no (a control write) |
| **tag** (`emit_tag`) | device→app | device | no (fire-and-forget event) |
| **prompt** (`ask`) | **device→app→device** | **device** | **yes** |

A prompt is **device-initiated** (a sink is operator-initiated) and **needs a
correlated answer routed back to the device** (a source/tag are fire-and-forget). It
does not decompose into source + sink: a source can't block for an answer, and a sink
is the wrong initiator. So it warrants its own channel rather than a convention bolted
onto the other three.

## Architecture — an exact mirror of the `emit_tag` channel

The device→tag emitter (DESIGN §7.3) is the precedent: a **platform-injected**
device→app channel, so a driver needs zero per-device plumbing. The interaction
channel mirrors it part-for-part:

| device→tag (§7.3) | device→prompt (this) |
|-------------------|----------------------|
| `BaseDevice.emit_tag(marker)` | `BaseDevice.ask(prompt, on_response)` |
| `BaseDevice.set_tag_sink(sink)` (platform-injected, no-op until wired) | `BaseDevice.set_prompt_sink(sink)` (same) |
| `DeviceManager.device_tag = Signal(object)` | `DeviceManager.device_prompt = Signal(object, object)` — `(Prompt, on_response)` |
| injected in `DeviceManager._wire_tags` on add / add_user_device | injected in the same `_wire_tags` |
| `app._on_device_tag` via `QueuedConnection` → `markers.upsert` | `app._on_device_prompt` via `QueuedConnection` → `PendingInteractions.add` |
| store: `MarkerModel` (`markers.py`) | store: `PendingInteractions` (`ui/interactions.py`) |

- **`Prompt`** (`core/interaction.py`) is a **Qt-free**, JSON-serializable dataclass
  (like `core.tag`): `id`, `device_id`, `title`/`question`, `kind`
  (`confirm` | `choice` | `text` | `acknowledge`), `options` (for `choice`),
  `severity` (`info` | `warn` | `critical`), an optional `timeout` + `on_timeout`
  policy (`abort` | `stay` | a default answer), and a created time. It is Qt-free so
  the control surface (and, later, the hub) can serialize it without a GUI toolkit.
- **Threading**: a prompt may be raised from a device poll/reader thread. The manager
  `Signal` + `QueuedConnection` marshals `(prompt, on_response)` onto the GUI thread,
  exactly like `device_tag`. `on_response` is then invoked on the GUI thread when the
  operator answers, so a driver must make it GUI-safe (schedule any blocking hardware
  act off-thread itself — e.g. via `manager.write`).

## The answering model — an inbox, not a modal

Answering is deliberately **non-blocking** (no hard app-modal that freezes the app):

- **One shared store, first-responder-wins.** `PendingInteractions` is the single
  source of truth the inbox, the arrival toast, the control surface and the hub relay
  all read + resolve. `resolve(id, answer, by=…)` checks the answer against the
  prompt's kind (see *Typed answers* below), invokes the stored `on_response`
  **exactly once**, records **who** answered + **when**, drops the prompt, and signals.
  A second answer (a race between two surfaces) is a no-op.
- **A persistent Requests inbox** (its own dock, tabbed with Events) with an
  always-visible **pending count** in the dock title.
- **Answer controls AUTO-GENERATED from `kind`** — `confirm`→[Yes]/[No],
  `choice`→one button per option, `text`→field+submit, `acknowledge`→[OK]. The
  structured prompt **is** the UI spec, so a new device's new prompt renders with zero
  new UI code (`build_answer_controls`).
- **A non-blocking arrival toast** (answerable inline) that tucks into the inbox after
  a few seconds.
- **The raising device shows "⏳ awaiting operator"** on its device card while a
  request is open.
- **Severity.** Routine (`info`/`warn`) → quiet toast + inbox. **`critical` → a sticky
  banner that never auto-dismisses** (highlighted), never a hard modal — and critical
  prompts **never auto-resolve on timeout**: they abort or stay pending, never silently
  proceed.
- **Provenance auto-tag.** On every resolve the app drops an `origin=device`,
  immutable timeline tag recording the outcome and who answered ("↩ Yes — answered by
  operator"), so the interaction is a durable fact on the shared clock.

## Answerable by an agent (and, later, a remote operator)

Two control-surface verbs make prompts answerable by an LLM/agent over the localapi,
through the same store (so it is still first-responder-wins):

- **`device.prompts`** (read scope) — list open requests as JSON, each with the `kind`
  that says how to answer.
- **`device.respond {id, answer}`** (control scope) — resolve one. `answer` matches the
  kind (bool for confirm, an option for choice, a non-blank string for text, `true` for
  acknowledge). A wrong-typed answer is refused with an error (`answer refused: …`) and
  the request stays open — the GUI can only produce well-typed answers, but a connector
  posts free JSON, and a wrong-typed answer must never drive hardware. The resolving
  connector's name is recorded on the provenance tag (`answered by connector:<name>`).

## Typed answers (G12)

Every answer, from every surface — the inbox and toast, the local API, a hub viewer — is
checked against the prompt's `kind` **once, in the store** (`PendingInteractions.respond`,
with the Qt-free `core.interaction.coerce_answer`), before the driver's `on_response`
sees it:

| kind | accepted (the driver gets) | refused |
|------|----------------------------|---------|
| `confirm` | `true` / `false` (a bool) | anything else: `"yes"`, `"no"`, `1`, a trigger, no value |
| `choice` | one of `options` (a string naming an option is that option: the hub carries options as text) | anything else |
| `text` | a non-blank string | blank, a number, a bool, no value |
| `acknowledge`, a `choice` without options, an unknown kind (all render a single OK) | `true`, or the wire's bare trigger → `true` | `false`, any other value, no value |

A refused answer is **never read as True**: the prompt stays open, the driver is not
called, no provenance tag is written, the store logs a WARNING and emits `refused`, and
the app says it on the status line ("Answer refused — …; the request is still open").
The local API returns the reason as its error. A driver's own timeout default goes
through the same check (a mistyped default is not given; the prompt stays pending). A
critical prompt still never proceeds by itself. The reason is bounded (at most 300
characters; a long answer is elided in it), as it is sent on to every viewer; the agent
also cuts a hub answerer's label (`by`) to 120 characters.

**A remote card of a kind this build does not know.** On a viewer, a remote card's answer
is relayed to the owning agent, which checks it again with its own build. For a known kind
the viewer checks it too (as above); for a kind the viewer does not know, only the owner
(a newer build) can judge it, so the viewer passes any value but none on unchanged
(`coerce_answer(..., relayed=True)`), as 1.4.0's local API did. A new kind must still be
answerable from benches at the release floor: their inbox shows it as a single OK
(`true`), and only their local API can send another value.

**Hub answers.** The agent hands a viewer's `PromptResponse` on exactly as it came —
`boolean` → a bool, `text` → a string, a bare `trigger` → `TRIGGER`, no value →
`NO_ANSWER` (both falsy sentinels) — and the store does the check (before this, a trigger
or a value-less response arrived as `True`). The hub (v1.2.1, as deployed) acks
`RespondPrompt` as soon as it queues the answer and has no way to carry a refusal back to
the viewer. So for a refused hub answer the agent **closes the prompt on the hub** with
`answer_text = "refused: <reason>"` and **opens the same question again under a new hub
id** (`HubAgent.reissue_prompt`): every viewer, 1.4.0 included, sees the card go and come
back, answerable. An answer to the old id that reaches the hub after the close is refused
there (ok=false). One the hub had already queued (and acked) reaches the agent after the
re-ask: it answers the same, still open question, so the agent maps it to the prompt
(the original id and the newest 32 ids it was re-asked away from) and the store checks and
counts it like any other — first responder wins, nothing is dropped unseen. Locally
nothing changes: the store, the driver and the provenance tag keep the prompt's own id;
the agent's open-prompt mirror maps it to the id the hub knows (also for re-announces,
the reconnect replay and the final close). A bench that is agent and viewer at once (the
default) gets its own prompt events echoed back; it ignores the echo of its re-asked
prompts (the old id's close, the new id's open), and a close of any of its own still-open
prompts, so its card stays put and no duplicate "remote" card appears. (The same guard
keeps its prompts when the hub closes them for a dropped agent session; the agent
re-publishes them on reconnect.)

**Re-asks are paced** (`ui.interactions.HubReasks`): at most one per prompt per second.
Refusals inside that window fold into one re-ask at its end, with the latest reason, so
a client that keeps sending wrong answers (the hub has no authentication, G8) cannot make
every viewer's card, toast and — for a critical prompt — Requests dock come and go faster
than that; an answer meanwhile still counts, and an answered prompt is not re-asked. The
bench remembers the newest 32 hub ids per prompt for the echo guard. G8 itself is not
closed by this: any hub client can still open prompts of its own on every viewer.

**The LSC.** A confirm `RESPOND`s the affirmative option only for the bool `True`; any
other answer that somehow reached the driver is the negative option, never a truthy yes.

## Safety model — an answer is intent, not a bypass

The device stays the safety authority. An answer delivered through this channel is the
operator's **intent**, exactly like a value written to a **sink**; it does **not** mean an
interlock was satisfied. A driver that receives `on_response(True)` for "arm retracted?"
must still **re-check its own conditions** before acting — the host (or a hub operator, or
an agent via `device.respond`) is never a substitute for the device's local gating. Two
concrete guarantees back this up:

- **Timeout is the device's policy, not a second authority.** The host only applies the
  `on_timeout` the *raising device declared on the Prompt*, and a `critical` prompt never
  auto-resolves on a default (it aborts or stays pending). The host adds no timeout the
  device didn't ask for.
- **A withdrawn or failed request never reads as a satisfied one.** If the device is
  removed while a request is open, the app **withdraws** it (`PendingInteractions.withdraw`)
  — it leaves the inbox with *no* answer and *no* callback into the now-dead driver, rather
  than lingering answerable. And if the driver's `on_response` throws (e.g. the ack write
  failed), the provenance tag records the failure (`⚠ device ack FAILED`, `ok:false`)
  instead of claiming the device proceeded.

## Deliberately deferred

- **Who may answer.** Any hub viewer and any paired local-API connector may answer any
  prompt (first responder wins); answers are typed, not yet authorised. Restricting
  control answers to the controller bench needs operator identity on the wire, a hub
  change (planned with RBAC).
- **A refusal reason on the viewer.** A viewer only sees the card close and come back.
  The reason travels in `PromptClosed.answer_text`, but neither the deployed hub nor any
  viewer records or shows it yet; it is logged (WARNING) and shown only on the owning
  bench.
- Toast/banner visual polish (positioning, stacking multiple arrivals) is intentionally
  minimal; the surface is functional and offscreen-constructible for review.
