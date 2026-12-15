"""The Requests inbox — the device→app→device request/response surface (core.interaction).

The Qt half of the interaction channel (the tag-store analogue of ``markers.py``):

  * :class:`PendingInteractions` — a QObject store of OPEN prompts (id → prompt + its
    driver ``on_response`` callback + who/when answered). It is the SINGLE source of
    truth the inbox, the arrival toast, the control surface and the hub relay all
    read + resolve, so answering is first-responder-wins: ``resolve`` checks the answer
    against the prompt's kind (``core.interaction.coerce_answer``: a value-less or
    mismatched answer is refused, the prompt stays open), invokes the stored callback
    exactly once, records the responder, drops the prompt, and signals.
  * :func:`build_answer_controls` — the answer widgets AUTO-GENERATED from a prompt's
    ``kind`` (confirm→[Yes]/[No], choice→option buttons, text→field+submit,
    acknowledge→[OK]). The structured prompt IS the UI spec, so a new device's new
    prompt renders with zero new UI code — used by BOTH the inbox and the toast.
  * :class:`RequestsPanel` — the persistent inbox dock (a badge count + one card per
    open request, critical ones pinned + highlighted).
  * :class:`RequestToast` — a non-blocking arrival banner, answerable inline, that
    auto-tucks into the inbox after a few seconds (a CRITICAL one is sticky, and a
    routine arrival never displaces it).
  * :class:`HubReasks` — an owning bench's paced re-ask of a prompt on the hub after a
    viewer's answer to it was refused (G12).

Threading: a prompt arrives on the manager's ``device_prompt`` signal (QueuedConnection),
so everything here runs on the GUI thread; the driver's ``on_response`` runs here too and
must be GUI-safe (the driver schedules any blocking hardware act off-thread itself).
"""

from __future__ import annotations

import logging
import time

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QObject, Qt, QTimer, Signal
from qtpy.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.interaction import (
    ABORT, CHOICE, CONFIRM, STAY, TEXT, AnswerRefused, coerce_answer, prompt_to_dict)

log = logging.getLogger("interaction")

# severity → the card/banner accent colour (routine is quiet; critical shouts).
_SEVERITY_COLOR = {"info": "#4dabf7", "warn": "#ffa94d", "critical": "#f03e3e"}

# Flood guard: a driver bug that calls ask() every poll cycle mints a fresh-id prompt
# each time (so id-dedup can't help) and would fill the store unbounded. Past this many
# OPEN prompts for one device we drop new ones (and log) rather than melt the inbox.
_MAX_OPEN_PER_DEVICE = 64


class _Open:
    """One open prompt + its driver callback + the answer bookkeeping (who/when)."""

    def __init__(self, prompt, on_response, relayed=False):
        self.prompt = prompt
        self.on_response = on_response
        self.relayed = relayed        # answers go on to the owning agent over the hub
        self.answer = None
        self.answered_by = None       # "operator" | "connector:<name>" | "timeout:*"
        self.answered_at = None       # epoch seconds
        self.ok = True                # did on_response run cleanly? (False → audit records the failure)


class PendingInteractions(QObject):
    """The open-prompt store — the shared, first-responder-wins answer book.

    Signals:
      * ``changed``   — any mutation (coarse, no-arg) → the inbox re-renders + badges update.
      * ``added``     — a NEW prompt arrived (the Prompt) → the arrival toast pops.
      * ``resolved``  — a prompt was answered (the :class:`_Open` record: prompt + answer
                        + answered_by/at) → the app auto-emits the provenance tag.
      * ``refused``   — an answer did not fit the prompt's kind (prompt, by, reason); the
                        prompt stays open → the app says so (and re-asks a hub viewer).
    """

    changed = Signal()
    added = Signal(object)
    resolved = Signal(object)
    refused = Signal(object, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._open: dict[str, _Open] = {}
        self._timers: dict[str, QTimer] = {}

    # -- mutations -----------------------------------------------------------
    def add(self, prompt, on_response=None, *, relayed: bool = False) -> str:
        """File a device-raised prompt. Idempotent by id (a re-delivered prompt is
        ignored). Arms the timeout timer if the prompt declares one. A device that
        floods the store past _MAX_OPEN_PER_DEVICE open prompts is throttled (the new
        prompt is dropped + logged) so a driver bug can't melt the inbox. ``relayed``:
        a viewer's remote card, whose ``on_response`` relays the answer to the owning
        agent, which checks it again (see ``coerce_answer``'s ``relayed``)."""
        if prompt.id in self._open:
            return prompt.id
        if sum(1 for e in self._open.values()
               if e.prompt.device_id == prompt.device_id) >= _MAX_OPEN_PER_DEVICE:
            log.warning("device %s already has %d open prompts — dropping %s (flood guard)",
                        prompt.device_id, _MAX_OPEN_PER_DEVICE, prompt.id)
            return prompt.id
        self._open[prompt.id] = _Open(prompt, on_response, relayed)
        if prompt.timeout and prompt.timeout > 0:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda pid=prompt.id: self._timed_out(pid))
            t.start(int(prompt.timeout * 1000))
            self._timers[prompt.id] = t
        self.added.emit(prompt)
        self.changed.emit()
        return prompt.id

    def resolve(self, pid: str, answer, by: str = "operator") -> bool:
        """Answer prompt ``pid`` with ``answer`` (recording WHO via ``by``): True once
        answered, False if it was already gone. See :meth:`respond`; raises
        :class:`~ferrodac.core.interaction.AnswerRefused` like it."""
        return self.respond(pid, answer, by) is not None

    def respond(self, pid: str, answer, by: str = "operator"):
        """Answer prompt ``pid`` with ``answer`` (recording WHO via ``by``) → the typed
        answer the driver got. The FIRST caller wins: if it is already gone (answered by
        another surface) this is a no-op returning None. The answer is checked against
        the prompt's kind first, here and only here for every surface
        (``core.interaction.coerce_answer``): one that does not fit is REFUSED — logged,
        ``refused`` emitted, :class:`AnswerRefused` raised, the prompt left open and the
        driver not called. Otherwise invokes the driver's ``on_response(answer)`` once,
        drops the prompt, and emits ``resolved`` + ``changed``. Runs on the GUI thread."""
        entry = self._open.get(pid)
        if entry is None:
            return None                      # already answered — first-responder wins
        try:
            typed = coerce_answer(entry.prompt, answer, relayed=entry.relayed)
        except AnswerRefused as exc:         # the reason names the answer, bounded
            log.warning("prompt %s: answer from %.120s refused — %s; the request stays open",
                        pid, by, exc)
            self.refused.emit(entry.prompt, str(by), str(exc))
            raise
        self._deliver(pid, typed, by)
        return typed

    def _deliver(self, pid: str, answer, by: str) -> bool:
        """Settle prompt ``pid`` with an answer that needs no kind check (a typed one, or
        a timeout policy's): the driver's ``on_response(answer)`` once, drop, signal."""
        entry = self._open.pop(pid, None)
        if entry is None:
            return False                     # already answered — first-responder wins
        timer = self._timers.pop(pid, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()              # don't accumulate dead timers on the long-lived store
        entry.answer = answer
        entry.answered_by = by
        entry.answered_at = time.time()
        cb = entry.on_response
        if cb is not None:
            try:
                cb(answer)                   # the driver acts (must be GUI-safe — see module doc)
            except Exception:                # a bad driver callback must not break the store
                entry.ok = False             # …but the audit tag must not claim it succeeded
                log.exception("prompt %s on_response failed", pid)
        self.resolved.emit(entry)
        self.changed.emit()
        return True

    def _timed_out(self, pid: str) -> None:
        """Apply the prompt's on_timeout policy. A CRITICAL prompt never silently
        proceeds: only an explicit ABORT is honoured, else it stays pending. A default
        answer that does not fit the prompt's kind is not given either (it stays
        pending, logged): a driver's mistyped default must not read as yes."""
        entry = self._open.get(pid)
        if entry is None:
            return
        policy = entry.prompt.on_timeout
        if policy == STAY:
            return                           # left pending forever (re-timer not re-armed)
        if entry.prompt.is_critical and policy != ABORT:
            return                           # critical never auto-answers on a default
        if policy == ABORT:
            self._deliver(pid, None, by="timeout:abort")   # the policy, not an answer
            return
        try:
            default = coerce_answer(entry.prompt, policy)  # a literal default answer
        except AnswerRefused as exc:         # the reason names the default, bounded
            log.warning("prompt %s: timeout default not given — %s; it stays open", pid, exc)
            return
        self._deliver(pid, default, by="timeout")

    def withdraw(self, *device_ids) -> int:
        """Drop every OPEN prompt raised by one of these device ids WITHOUT invoking
        on_response — the request is being RETIRED, not answered (the device was removed,
        or resolved it locally / on another transport). This is the counterpart to
        first-responder-wins for the case where the answer never comes through this app:
        it clears the inbox/toast + kills the timer, but emits no ``resolved`` (no
        provenance tag, no callback into a possibly-dead driver). Returns how many went.
        Match on device_id (the prompt carries data_id = uuid-or-instance_id), so pass
        both the uuid and the instance_id, like ``has_pending``."""
        ids = {d for d in device_ids if d}
        return self._drop([pid for pid, e in self._open.items() if e.prompt.device_id in ids])

    def withdraw_ids(self, *prompt_ids) -> int:
        """Retire specific OPEN prompts BY id, WITHOUT invoking on_response — the device (its
        front panel / another transport) or a future hub peer already resolved them, so they
        must leave the inbox without this app answering (no double-answer, no provenance tag).
        The per-prompt counterpart to :meth:`withdraw` (which retires by device). Returns how
        many were dropped."""
        return self._drop([pid for pid in prompt_ids if pid in self._open])

    def _drop(self, victims: list) -> int:
        """Remove open prompts (by id) + their timers and signal — the shared body of
        withdraw / withdraw_ids. Never touches on_response (a withdrawal is not an answer)."""
        for pid in victims:
            self._open.pop(pid, None)
            t = self._timers.pop(pid, None)
            if t is not None:
                t.stop()
                t.deleteLater()
        if victims:
            self.changed.emit()
        return len(victims)

    def clear(self) -> None:
        for t in self._timers.values():
            t.stop()
            t.deleteLater()
        self._timers.clear()
        if self._open:
            self._open.clear()
            self.changed.emit()

    # -- queries -------------------------------------------------------------
    def get(self, pid: str):
        entry = self._open.get(pid)
        return entry.prompt if entry is not None else None

    def pending(self) -> list:
        """Open prompts, oldest first (critical-first is a VIEW concern, not the model)."""
        return [e.prompt for e in sorted(self._open.values(),
                                         key=lambda e: e.prompt.created)]

    def count(self) -> int:
        return len(self._open)

    def has_pending(self, *device_ids) -> bool:
        """True if any open prompt was raised by one of these device ids (uuid or
        instance_id) — drives the raising device's '⏳ awaiting operator' indicator."""
        ids = {d for d in device_ids if d}
        return any(e.prompt.device_id in ids for e in self._open.values())

    def to_list(self) -> list:
        """The open prompts as JSON-able dicts — what the control surface returns."""
        return [prompt_to_dict(p) for p in self.pending()]


# --------------------------------------------------------------------------- #
#  The owning bench's re-ask of a prompt whose hub answer was refused (G12)
# --------------------------------------------------------------------------- #
REASK_MIN_S = 1.0     # at most one re-ask per prompt per this many seconds
REASK_KEEP = 32       # the newest hub ids per prompt remembered as ours (the echo guard)
_now = time.monotonic   # the pacing clock (a test sets it)


class HubReasks(QObject):
    """AGENT: asks a prompt again on the hub after a viewer's answer to it was refused.

    The deployed hub acks a RespondPrompt as soon as it queues it and has no way to carry
    a refusal back, so the owning bench closes the prompt on the hub with
    ``answer_text`` "refused: <reason>" and opens the same question under a new hub id —
    ``reissue(prompt_id, answer_text, by) → new hub id | None`` (HubController.
    reissue_prompt → HubAgent.reissue_prompt): every viewer, 1.4.0 included, gets the
    card back. The local prompt keeps its id.

    Paced: at most one re-ask per prompt per REASK_MIN_S. A refusal inside that window is
    folded into a single re-ask at its end (with the latest reason), so a client that
    keeps sending wrong answers (the hub has no authentication, G8) cannot make every
    viewer's card, toast and — for a critical prompt — Requests dock come and go faster
    than that. An answer to the prompt's current hub id in the meantime is checked and
    counted as usual; a refused answer's viewer waits at most REASK_MIN_S for its card.

    :meth:`owns` — a hub id one of our prompts was re-asked under (the newest REASK_KEEP
    per prompt; ids of answered prompts are dropped on the next re-ask). A bench that is
    agent and viewer gets those back on its own viewer stream; they are not another
    bench's prompts."""

    def __init__(self, store, reissue, parent=None):
        super().__init__(parent)
        self._store = store
        self._reissue = reissue
        self._ids: dict = {}        # hub id -> local prompt id, oldest first
        self._last: dict = {}       # local prompt id -> _now() of its last re-ask
        self._due: dict = {}        # local prompt id -> (answer_text, by) awaiting its window
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._flush)

    def refused(self, prompt_id, answer_text: str, by: str) -> None:
        """A hub answer to ``prompt_id`` was refused (the store already said so): re-ask
        it now, or at the end of its window when it was re-asked less than REASK_MIN_S
        ago."""
        if self._wait(prompt_id) <= 0:
            self._due.pop(prompt_id, None)
            self._reask(prompt_id, answer_text, by)
            return
        self._due[prompt_id] = (answer_text, by)
        self._arm()

    def owns(self, hub_id) -> bool:
        return hub_id in self._ids

    def _wait(self, prompt_id) -> float:
        last = self._last.get(prompt_id)
        return 0.0 if last is None else REASK_MIN_S - (_now() - last)

    def _reask(self, prompt_id, answer_text, by) -> None:
        if self._store.get(prompt_id) is None:
            return                  # answered or withdrawn meanwhile: nothing to ask again
        self._last[prompt_id] = _now()
        new_id = self._reissue(prompt_id, answer_text, by)
        is_open = self._store.get
        self._ids = {h: pid for h, pid in self._ids.items() if is_open(pid) is not None}
        self._last = {pid: t for pid, t in self._last.items() if is_open(pid) is not None}
        if not new_id:
            return                  # not an agent (any more): nothing went to the hub
        self._ids[new_id] = prompt_id
        mine = [h for h, pid in self._ids.items() if pid == prompt_id]
        for h in mine[:-REASK_KEEP]:
            del self._ids[h]

    def _arm(self) -> None:
        if not self._due:
            self._timer.stop()
            return
        wait = min(self._wait(pid) for pid in self._due)
        self._timer.start(max(0, int(wait * 1000) + 1))

    def _flush(self) -> None:
        for pid, (answer_text, by) in list(self._due.items()):
            if self._store.get(pid) is None:
                del self._due[pid]
            elif self._wait(pid) <= 0:
                del self._due[pid]
                self._reask(pid, answer_text, by)
        self._arm()


# --------------------------------------------------------------------------- #
#  Answer controls — AUTO-GENERATED from the prompt's kind (the UI spec)
# --------------------------------------------------------------------------- #
def build_answer_controls(prompt, respond) -> list:
    """The answer widgets for ``prompt``, wired to call ``respond(answer)``. Derived
    entirely from ``prompt.kind`` so a new device's new prompt renders with zero new
    UI code. Shared by the inbox card and the arrival toast."""
    kind = prompt.kind
    if kind == CONFIRM:
        yes, no = QPushButton("Yes"), QPushButton("No")
        yes.clicked.connect(lambda: respond(True))
        no.clicked.connect(lambda: respond(False))
        return [yes, no]
    if kind == CHOICE:
        btns = []
        for opt in (prompt.options or []):
            b = QPushButton(str(opt))
            b.clicked.connect(lambda _=False, o=opt: respond(o))
            btns.append(b)
        return btns or [_ack_button(respond)]      # a choice with no options degrades to OK
    if kind == TEXT:
        edit = QLineEdit()
        edit.setPlaceholderText("Type an answer…")
        submit = QPushButton("Submit")

        def _submit(*_a, e=edit, r=respond):
            txt = e.text()
            if txt.strip():                 # ignore an empty/blank submit — don't answer with ""
                r(txt)
        submit.clicked.connect(_submit)
        edit.returnPressed.connect(_submit)
        return [edit, submit]
    # ACKNOWLEDGE (and any unknown kind) — a single OK
    return [_ack_button(respond)]


def _answer(store, pid, answer, by: str = "operator") -> bool:
    """A UI responder: answer through the shared store. The controls only build typed
    answers, but a refusal must never raise out of a Qt slot: the store has logged it
    and emitted ``refused`` (the app says it), and the request stays open."""
    try:
        return store.resolve(pid, answer, by=by)
    except AnswerRefused:
        return False


def _ack_button(respond) -> QPushButton:
    ok = QPushButton("OK")
    ok.clicked.connect(lambda: respond(True))
    return ok


def _age_text(prompt) -> str:
    secs = max(0.0, time.time() - prompt.created)
    if secs < 90:
        return f"{secs:.0f}s ago"
    return f"{secs / 60:.0f}m ago"


# --------------------------------------------------------------------------- #
#  Requests inbox (dock) — a persistent list + a badge of pending prompts
# --------------------------------------------------------------------------- #
class RequestsPanel(QWidget):
    """The persistent Requests inbox: a badge count + one card per open prompt, each
    with answer controls auto-generated from its kind. Critical prompts sort first and
    are highlighted. Answering resolves through the shared store (first-responder-wins).
    ``device_name`` maps a device_id → a friendly name for the card header (optional)."""

    def __init__(self, store: PendingInteractions, device_name=None, parent=None):
        super().__init__(parent)
        self.store = store
        self._device_name = device_name or (lambda did: did)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        self._label = QLabel("Requests")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        root.addWidget(self._label)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        self._layout = QVBoxLayout(host)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)
        self._age_labels = []      # (QLabel, prompt) — refreshed in place on the age tick
        store.changed.connect(self._rebuild)
        # a live age readout WITHOUT rebuilding the cards: the slow tick only re-texts the
        # age labels. (Rebuilding here would destroy an in-progress text answer + its focus
        # every 5 s — a full _rebuild happens only when the prompt SET changes, on changed.)
        self._tick = QTimer(self)
        self._tick.setInterval(5000)
        self._tick.timeout.connect(self._refresh_ages)
        self._tick.start()
        self._rebuild()

    def _refresh_ages(self):
        for lbl, p in self._age_labels:
            try:
                lbl.setText(_age_text(p))
            except RuntimeError:               # a card was torn down since the last rebuild
                pass

    def _clear(self):
        while self._layout.count():
            item = self._layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _rebuild(self):
        self._clear()
        self._age_labels = []                  # stale after _clear's deleteLater — rebuild below
        prompts = self.store.pending()
        # critical-first, then oldest-first — the view's ordering, not the model's
        prompts.sort(key=lambda p: (not p.is_critical, p.created))
        n = len(prompts)
        self._label.setText(f"Requests  ({n})" if n else "Requests")
        if not prompts:
            ph = QLabel("No open requests.\nDevices ask here when they need an answer "
                        "to proceed.")
            ph.setStyleSheet("color:#7f8a99;")
            ph.setWordWrap(True)
            self._layout.addWidget(ph)
        else:
            for p in prompts:
                self._layout.addWidget(self._card(p))
        self._layout.addStretch(1)

    def _card(self, prompt) -> QFrame:
        accent = _SEVERITY_COLOR.get(prompt.severity, "#4dabf7")
        card = QFrame()
        card.setObjectName("RequestCard")
        border = "2px solid" if prompt.is_critical else "1px solid"
        card.setStyleSheet(
            f"#RequestCard {{ background:#171c26; border:{border} {accent};"
            " border-radius:8px; }")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(5)
        head = QHBoxLayout()
        head.setSpacing(6)
        dot = QLabel()
        dot.setFixedSize(10, 10)
        dot.setStyleSheet(f"background:{accent}; border-radius:5px;")
        who = QLabel((("🚨 " if prompt.is_critical else "⏳ ")
                      + self._device_name(prompt.device_id)))
        who.setStyleSheet("font-weight:700;")
        age = QLabel(_age_text(prompt))
        age.setStyleSheet("color:#7f8a99; font-size:10px;")
        self._age_labels.append((age, prompt))     # re-texted in place by the age tick
        head.addWidget(dot)
        head.addWidget(who)
        head.addStretch(1)
        head.addWidget(age)
        lay.addLayout(head)
        q = QLabel(prompt.title or prompt.question or "(no question)")
        q.setWordWrap(True)
        lay.addWidget(q)
        if prompt.title and prompt.question:
            sub = QLabel(prompt.question)
            sub.setStyleSheet("color:#8b95a4; font-size:11px;")
            sub.setWordWrap(True)
            lay.addWidget(sub)
        controls = QHBoxLayout()
        controls.setSpacing(4)
        for w in build_answer_controls(prompt, self._responder(prompt.id)):
            controls.addWidget(w)
        controls.addStretch(1)
        lay.addLayout(controls)
        return card

    def _responder(self, pid):
        # resolve through the shared store so the inbox, the toast and the control
        # surface all race into ONE answer book (first-responder-wins).
        return lambda answer: _answer(self.store, pid, answer)


# --------------------------------------------------------------------------- #
#  Arrival toast — a non-blocking banner, answerable inline
# --------------------------------------------------------------------------- #
class RequestToast(QFrame):
    """A floating arrival banner for a newly-raised prompt: answerable inline, it
    auto-tucks (hides) after a few seconds so it never blocks — EXCEPT a critical one,
    which is sticky (stays until answered). It resolves through the same store as the
    inbox, so answering it here or there is the same first-responder-wins act. Parent it
    to the main window; call :meth:`offer` on each arrival (a routine prompt never
    displaces a visible critical banner — it waits in the inbox) and :meth:`reposition`
    on resize. When the shown prompt leaves the store (answered on any surface, or
    withdrawn), the oldest still-open critical prompt takes its place, else the banner
    hides. Never a hard modal."""

    _DISMISS_MS = 7000

    def __init__(self, store: PendingInteractions, device_name=None, parent=None):
        super().__init__(parent)
        self.store = store
        self._device_name = device_name or (lambda did: did)
        self._pid = None
        self._content = None           # the current presentation's widget (one per present)
        self.setObjectName("RequestToast")
        self.setFrameShape(QFrame.StyledPanel)
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(12, 10, 12, 10)
        self._lay.setSpacing(6)
        self._dismiss = QTimer(self)
        self._dismiss.setSingleShot(True)
        self._dismiss.timeout.connect(self.hide)
        self.hide()
        # if the shown prompt gets answered elsewhere, retire (or replace) the banner
        store.changed.connect(self._on_changed)

    def offer(self, prompt) -> bool:
        """An arrival → present it, unless a visible CRITICAL banner is still open and
        ``prompt`` is routine: then decline (return False) — the prompt stays in the
        inbox and the status bar, and the critical banner stays up."""
        shown = (self.store.get(self._pid)
                 if self._pid is not None and not self.isHidden() else None)
        if shown is not None and shown.is_critical and not prompt.is_critical:
            return False
        self.present(prompt)
        return True

    def _clear_content(self) -> None:
        """Tear down the current presentation's widget (title, question, answer row,
        Later). hide() BEFORE the reparent, as _common.clear_layout does: a visible widget
        reparented to None is a pending top-level until its deleteLater lands (a popup
        flash on Windows)."""
        c, self._content = self._content, None
        if c is not None:
            self._lay.removeWidget(c)
            c.hide()
            c.setParent(None)
            c.deleteLater()

    def present(self, prompt) -> None:
        """Show the banner for ``prompt`` (replacing any current one), answerable inline.
        Unconditional — arrivals go through :meth:`offer`, which keeps a critical banner up."""
        self._pid = prompt.id
        self._clear_content()
        accent = _SEVERITY_COLOR.get(prompt.severity, "#4dabf7")
        self.setStyleSheet(
            f"#RequestToast {{ background:#1b2130; border:2px solid {accent};"
            " border-radius:10px; }")
        content = QWidget(self)
        lay = QVBoxLayout(content)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        title = QLabel((("🚨 " if prompt.is_critical else "⏳ ")
                        + self._device_name(prompt.device_id)))
        title.setStyleSheet("font-weight:700;")
        lay.addWidget(title)
        q = QLabel(prompt.title or prompt.question or "(no question)")
        q.setWordWrap(True)
        lay.addWidget(q)
        row = QHBoxLayout()
        row.setSpacing(4)
        # a replaced presentation's buttons outlive it until their deleteLater lands:
        # they answer only while their content is still the shown one
        for w in build_answer_controls(
                prompt, lambda answer, pid=prompt.id, c=content: (
                    c is self._content and _answer(self.store, pid, answer))):
            row.addWidget(w)
        row.addStretch(1)
        later = QToolButton()          # tuck it away NOW without answering (it stays in the inbox)
        later.setText("Later")
        later.setToolTip("Dismiss this banner — the request stays in the Requests inbox")
        later.clicked.connect(self.hide)
        row.addWidget(later)
        lay.addLayout(row)
        self._content = content
        self._lay.addWidget(content)
        content.show()                 # explicit: a child added to a visible parent shows late
        self._lay.activate()
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        # routine prompts auto-tuck into the inbox; a critical one is sticky
        if prompt.is_critical:
            self._dismiss.stop()
        else:
            self._dismiss.start(self._DISMISS_MS)

    def reposition(self) -> None:
        """Anchor to the top-right of the parent, inset a little."""
        parent = self.parentWidget()
        if parent is None:
            return
        self.move(max(0, parent.width() - self.width() - 24), 16)

    def _on_changed(self) -> None:
        # the currently-shown prompt was answered/withdrawn (by any surface) → bring back
        # the oldest still-open critical prompt, else drop the banner
        if self._pid is None or self.store.get(self._pid) is not None:
            return
        critical = next((p for p in self.store.pending() if p.is_critical), None)
        if critical is not None:
            self.present(critical)
            return
        self._pid = None
        self._dismiss.stop()
        self._clear_content()
        self.hide()
