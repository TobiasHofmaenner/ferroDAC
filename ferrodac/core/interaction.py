"""The Prompt entity — a device→app→device REQUEST/RESPONSE (DESIGN §7.3).

A **Prompt** is the fourth device↔app primitive, alongside the three that exist:

  * **source** — device→app data, fire-and-forget (a Reading);
  * **sink**   — app→device control, operator-initiated (a write);
  * **tag**    — device→app event, fire-and-forget (``emit_tag`` → a Marker).

A prompt is the missing shape: a **device-INITIATED request that needs a
correlated answer before the device proceeds** — "Have you retracted the arm?
[Yes]/[No]". It does not decompose into source+sink (a source can't block for an
answer; a sink is operator-, not device-, initiated), so it warrants a first-class
channel. It is the request/response analogue of the §7.3 device→tag emitter:
``BaseDevice.ask`` mirrors ``emit_tag`` — a platform-injected sink so drivers need
zero per-device plumbing.

This module is deliberately **Qt-free** (like ``core.tag``) so the net layer can
serialize prompts without importing a GUI toolkit. The Qt store that owns the live,
open prompts — the ``PendingInteractions`` model — lives in ``ui/interactions.py``
(the tag analogue of ``markers.py``'s ``TagStore``).
"""

from __future__ import annotations

import reprlib
import time
import uuid as _uuid
from dataclasses import dataclass, field

# kind — the SHAPE of the answer the operator gives (a small CLOSED enum). The
# store/UI auto-render the answer controls FROM this (confirm→[Yes]/[No],
# choice→option buttons, text→field+submit, acknowledge→[OK]), so a new device's
# new prompt renders with zero new UI code — the structured prompt IS the UI spec.
# Every answer is checked against it by coerce_answer (below) before a driver sees it.
CONFIRM = "confirm"          # yes / no   → answer is a bool
CHOICE = "choice"            # one of `options`  → answer is an option string
TEXT = "text"                # freeform   → answer is a string
ACKNOWLEDGE = "acknowledge"  # just OK    → answer is True
KINDS = (CONFIRM, CHOICE, TEXT, ACKNOWLEDGE)

# severity — routine (info/warn) vs critical, borrowing the tag vocabulary. Routine
# prompts are quiet (toast + inbox); a CRITICAL prompt raises a sticky banner that
# never auto-dismisses and NEVER auto-resolves on timeout (it aborts or stays
# pending — never silently proceeds). See PendingInteractions._timed_out.
SEVERITIES = ("info", "warn", "critical")

# on_timeout — the policy when `timeout` elapses with no answer: abort the device's
# workflow, stay pending forever, or apply a default answer (any other value — a
# bool for confirm, an option for choice, a string for text). Critical prompts honour
# only ABORT/STAY (a default answer is refused for them — never silently proceed).
# NOTE: the sentinels are strings, so a kind=text default answer literally equal to
# "abort"/"stay" is read as the POLICY, not delivered as the answer (a negligible edge —
# no real free-text default is the word "abort"). Use ABORT/STAY for policy; any other
# value is the literal default answer.
ABORT = "abort"
STAY = "stay"


@dataclass
class Prompt:
    """A device-initiated request awaiting an operator answer. JSON-serializable so
    it crosses the control-surface wire (and, later, the hub to a remote operator).

    A driver builds one on its poll/reader thread and hands it to ``BaseDevice.ask``
    with an ``on_response(answer)`` callback; the platform marshals it to the GUI
    thread, files it in the shared ``PendingInteractions`` store, and renders it in
    the Requests inbox. The FIRST responder (inbox / toast / control surface / a
    hub viewer) wins — resolving invokes ``on_response`` exactly once, with the answer
    typed by :func:`coerce_answer` (an answer that does not fit the kind is refused and
    the prompt stays open)."""

    device_id: str                # the raising device's data_id (uuid, else instance_id)
    question: str = ""            # the full question ("Have you retracted the arm?")
    kind: str = CONFIRM           # confirm|choice|text|acknowledge (see KINDS)
    id: str = ""                  # UUID hex — correlates the answer back; auto if blank
    title: str = ""               # optional short headline (else the UI names the device)
    options: list = field(default_factory=list)   # for kind=choice — the answerable options
    severity: str = "info"        # info|warn|critical (see SEVERITIES)
    timeout: float | None = None  # seconds before on_timeout fires (None = wait forever)
    on_timeout: object = STAY     # "abort" | "stay" | a default answer (see ABORT/STAY)
    created: float = 0.0          # epoch seconds it was raised (auto if 0)

    def __post_init__(self):
        # A driver may leave id/created blank for ergonomics — mint them once here so
        # every prompt is correlatable and time-stamped without boilerplate per driver.
        if not self.id:
            self.id = _uuid.uuid4().hex
        if not self.created:
            self.created = time.time()

    @property
    def is_critical(self) -> bool:
        return self.severity == "critical"


def prompt_to_dict(p: Prompt) -> dict:
    return {"id": p.id, "device_id": p.device_id, "question": p.question,
            "kind": p.kind, "title": p.title, "options": list(p.options),
            "severity": p.severity, "timeout": p.timeout,
            "on_timeout": p.on_timeout, "created": p.created}


def prompt_from_dict(d: dict) -> "Prompt | None":
    if not d or d.get("device_id") is None:
        return None
    return Prompt(
        device_id=str(d["device_id"]), question=d.get("question", ""),
        kind=d.get("kind", CONFIRM), id=d.get("id", ""), title=d.get("title", ""),
        options=list(d.get("options") or []), severity=d.get("severity", "info"),
        timeout=d.get("timeout"), on_timeout=d.get("on_timeout", STAY),
        created=float(d.get("created", 0.0)))


# -- typed answers (G12) -------------------------------------------------------
# Every answer, from every surface (the inbox and toast, the local API, a hub viewer),
# passes coerce_answer exactly once, in PendingInteractions.respond, before it reaches
# the driver's on_response. A value-less or mismatched answer is REFUSED (AnswerRefused),
# never read as True: before this, a hub answer skipped the kind check and a hub
# response with no value, or a bare trigger, arrived as True.
class AnswerRefused(ValueError):
    """An answer that does not fit its prompt's kind. The message is the reason, said to
    whoever answered (the control-surface error, the hub's ``refused: <reason>`` close)."""


class _WireAnswer:
    """A hub answer that carries no value of its own (see NO_ANSWER / TRIGGER). FALSY, so
    a path that forgot the kind check can still never read one as yes."""

    __slots__ = ("_name",)

    def __init__(self, name: str):
        self._name = name

    def __repr__(self) -> str:
        return self._name

    def __bool__(self) -> bool:
        return False


# A hub PromptResponse with no value set. Refused for every kind.
NO_ANSWER = _WireAnswer("NO_ANSWER")
# A hub PromptResponse that is a bare trigger: the wire's acknowledge (the contract's
# ``bool trigger = 5; // acknowledge``). Accepted only where an OK button is the answer.
TRIGGER = _WireAnswer("TRIGGER")


# A refusal reason travels far: the hub close every viewer gets ("refused: <reason>"),
# the status line, the log. The answer in it comes from anyone who can reach the hub or
# the local API, so each part of the reason is bounded and the whole is capped.
_ANSWER_REPR = reprlib.Repr()
_ANSWER_REPR.maxstring = _ANSWER_REPR.maxother = 60
_ANSWER_REPR.maxlong = 40
_OPTIONS_REPR = reprlib.Repr()
_OPTIONS_REPR.maxlist = 6
_OPTIONS_REPR.maxstring = 20
MAX_REASON = 300        # characters; a reason is never longer


def _clip(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _shown(answer) -> str:
    """The refused answer as said in the reason (bounded: a huge answer is elided)."""
    if answer is None or answer is NO_ANSWER:
        return "no value"
    if answer is TRIGGER:
        return "a bare trigger"
    return _ANSWER_REPR.repr(answer)


def _refused(reason: str) -> AnswerRefused:
    return AnswerRefused(_clip(reason, MAX_REASON))


def coerce_answer(prompt, answer, *, relayed: bool = False):
    """``answer`` checked against ``prompt.kind`` → the typed answer the driver gets.
    Raises :class:`AnswerRefused` (with the reason, at most MAX_REASON characters) when
    it does not fit. Pure and idempotent: a typed answer passes unchanged.

    * confirm — True or False (a bool, never ``"no"``, ``1`` or a trigger).
    * choice — one of ``options``. A string that names an option is that option (the
      hub carries every option as text). A choice with no options renders a single OK
      (``ui.interactions.build_answer_controls``) and is answered like acknowledge.
    * text — a string that is not blank (the inbox never submits a blank one either).
    * acknowledge, and any kind this build does not know (both render a single OK) —
      True, or the wire's bare trigger; the answer is True.

    ``relayed``: the answer is not for a local driver but goes on over the hub to the
    prompt's owning agent, which checks it again with its own build (a viewer's remote
    card). For a kind THIS build does not know, that owner (a newer build) is the only
    one who can judge it, so any value passes here unchanged, as 1.4.0's local API
    passed it on; a known kind is checked here as everywhere.

    No value (None, a hub response with none) is refused for every kind. Timeout policy
    answers (ABORT's None) are not answers and never come through here."""
    kind = getattr(prompt, "kind", CONFIRM)
    options = list(getattr(prompt, "options", None) or [])
    said = f"'{_clip(kind, 40)}'"
    if answer is None or answer is NO_ANSWER:
        raise _refused(f"a {said} request needs an answer, got {_shown(answer)}")
    if kind == CONFIRM:
        if type(answer) is bool:
            return answer
        raise _refused(f"a 'confirm' request takes true or false, not {_shown(answer)}")
    if kind == CHOICE and options:
        for opt in options:              # bool is an int: True must not pick option 1
            if type(opt) is type(answer) and opt == answer:
                return opt
        if isinstance(answer, str):
            for opt in options:
                if str(opt) == answer:
                    return opt
        raise _refused(
            f"a 'choice' request takes one of "
            f"{_OPTIONS_REPR.repr([str(o) for o in options])}, not {_shown(answer)}")
    if kind == TEXT:
        if isinstance(answer, str) and answer.strip():
            return answer
        raise _refused(f"a 'text' request takes a non-blank string, not {_shown(answer)}")
    # acknowledge, a choice without options, an unknown kind: a single OK
    if answer is True or answer is TRIGGER:
        return True
    if relayed and kind not in KINDS:
        return answer                    # the owning agent knows this kind; it checks
    raise _refused(f"a {said} request takes true (OK), not {_shown(answer)}")
