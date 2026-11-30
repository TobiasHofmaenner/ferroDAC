"""DeviceLane: one ordered, conflating work lane per device (Qt-free).

The DeviceManager runs every operation on a device (a sink write, connect,
disconnect, an option change, a session-restore apply, a connection check) as a
:class:`LaneOp` submitted to that device's lane. A lane runs its ops one at a time,
in submission order, on its own daemon thread ``devlane-<name>``. submit() starts
the thread when there is work; it exits after ``idle_exit`` seconds without any,
and the next submit() starts a new one. So the writes to one device complete in
the order they were issued, and a device costs at most one thread while busy and
none while idle.

Conflation (submit(), only for a non-sync write whose merge class is not 'none';
the queue is walked from its tail):

  * At the most recent queued write to the same sink: if it is non-sync and of the
    same merge class, it takes the new value in place (latest wins, it keeps its
    slot, ``silent`` becomes the AND of both, its ``seq`` is re-stamped) and
    submit() returns THAT op; the new op is dropped and never runs or is delivered
    (wait on the returned op). Otherwise the new op is appended.
  * A 'tail' op (TOGGLE / ENUM) merges only when that write is the queue's tail, so
    nothing is reordered: a slow manual off-then-on is still sent twice.
  * A 'setpoint' op may pass only non-sync setpoint writes to other sinks. Anything
    else (an action, a toggle/enum write, a lifecycle op, a sync op) is a barrier:
    the op is appended.
  * Ops of merge class 'none' (ACTION sinks), sync ops and non-write ops are never
    merged.

Bound: a write is rejected when the queue already holds ``max_pending`` ops; it
comes back ``failed`` ('device busy: N commands pending — write dropped') and is
delivered. Other ops (lifecycle, option, restore, check) are never rejected. An op
submitted after close() comes back ``cancelled`` ('device removed'), undelivered.

Deadline: an op may carry ``deadline``, a time.monotonic() value (a remote
command's TTL). The lane checks it immediately before running the op: past it, the
op is not run and comes back ``failed`` ('expired, not applied'), delivered.
run_sync() also waits no longer than the deadline (see there).

Sync ops: run_sync() submits an op as ``sync`` and waits for it (the manager's
*_sync verbs). A sync op is never merged and no write merges across it, so the
caller's command is applied exactly, in order with the writes queued around it.

Completion: after an op has run, ``deliver(lane, op)`` is called on the lane
thread (for a rejected write, on the submitting thread). Once a closed lane has
drained, its lifecycle becomes 'closed', ``closed_event`` is set and
``deliver(lane, None)`` is called once. The DeviceManager's deliver marshals all of
these to the GUI thread.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

log = logging.getLogger("devicelane")

# op kinds
WRITE = "write"
CONNECT = "connect"
DISCONNECT = "disconnect"
OPTION = "option"
RESTORE = "restore"
CHECK = "check"

# merge classes of a write
MERGE_SETPOINT = "setpoint"
MERGE_TAIL = "tail"
MERGE_NONE = "none"

# op states
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

# the error of an op whose deadline had passed when the lane reached it (and what
# run_sync reports when the deadline ended its wait)
EXPIRED_DETAIL = "expired, not applied"


@dataclass(eq=False)
class LaneOp:
    """One unit of device work. ``run(op)`` does it on the lane thread; its return
    value lands in ``result``, an exception's message in ``error`` (state 'failed').
    ``done`` is set once the op has finished, failed, or been rejected/cancelled.
    An op with a ``deadline`` (time.monotonic()) that has passed when the lane
    reaches it is not run (state 'failed', error EXPIRED_DETAIL).
    Compared by identity (eq=False), so ``cancel(lambda o: o is op)`` works."""

    kind: str                                    # write | connect | disconnect | option | restore | check
    run: Callable[["LaneOp"], Any]
    sink_id: Optional[str] = None
    key: Optional[str] = None
    value: Any = None
    merge: str = MERGE_NONE                      # setpoint | tail | none (writes only)
    sync: bool = False                           # a caller waits on it: never merged, a barrier
    silent: bool = False                         # write: skip the active_changed refresh
    on_done: Optional[Callable[["LaneOp"], None]] = None   # GUI-thread completion callback
    seq: int = 0                                 # submit order (re-stamped on a merge)
    deadline: Optional[float] = None             # time.monotonic(): not run after it
    state: str = QUEUED                          # queued | running | done | failed | cancelled
    result: Any = None
    error: Optional[str] = None
    done: threading.Event = field(default_factory=threading.Event)


class DeviceLane:
    """The ordered work lane of one device (``device`` None for the manager's shared
    lane for devices that are not active). See the module docstring for ordering,
    conflation, the bound and completion."""

    def __init__(self, device, deliver: Callable[["DeviceLane", Optional[LaneOp]], None],
                 name: str, max_pending: int = 256, idle_exit: float = 10.0):
        self.device = device
        self.name = name
        self.max_pending = max_pending
        self.idle_exit = idle_exit
        self._deliver = deliver
        self._cond = threading.Condition()
        self._queue: deque[LaneOp] = deque()
        self._seq = 0
        self._closed = False
        self._finalized = False
        self.thread: Optional[threading.Thread] = None   # the running lane thread, if any
        self.stop_requested = False      # the device is being removed (set by the manager)
        self.lifecycle = "new"           # 'closed' once a closed lane has drained
        self.closed_event = threading.Event()

    # -- submission -----------------------------------------------------------
    def submit(self, op: LaneOp) -> LaneOp:
        """Queue ``op`` and return the op that carries it: ``op`` itself, or the
        queued write it merged into. Never blocks on the device."""
        rejected = False
        with self._cond:
            if self._closed:
                op.state = CANCELLED
                op.error = "device removed"
                op.done.set()
                return op
            if op.kind == WRITE and not op.sync and op.merge != MERGE_NONE:
                merged = self._merge(op)
                if merged is not None:
                    return merged
            self._seq += 1
            op.seq = self._seq
            if op.kind == WRITE and len(self._queue) >= self.max_pending:
                op.state = FAILED
                op.error = (f"device busy: {len(self._queue)} commands pending "
                            "— write dropped")
                op.done.set()
                rejected = True
            else:
                op.state = QUEUED
                self._queue.append(op)
                if self.thread is None:
                    self._start_thread()
                else:
                    self._cond.notify()
        if rejected:
            self._safe_deliver(op)
        return op

    def _merge(self, op: LaneOp) -> Optional[LaneOp]:
        """Under the lock: the queued write ``op`` merges into (now holding its value),
        or None when it must be appended. See the module docstring."""
        for back, q in enumerate(reversed(self._queue)):
            if q.kind == WRITE and q.sink_id == op.sink_id:
                if (not q.sync and q.merge == op.merge
                        and (op.merge == MERGE_SETPOINT or back == 0)):
                    q.value = op.value
                    q.silent = q.silent and op.silent
                    self._seq += 1
                    q.seq = self._seq
                    return q
                return None
            passable = (op.merge == MERGE_SETPOINT and q.kind == WRITE
                        and not q.sync and q.merge == MERGE_SETPOINT)
            if not passable:
                return None                      # a barrier
        return None

    def cancel(self, pred: Callable[[LaneOp], bool]) -> int:
        """Drop every QUEUED op for which ``pred(op)`` is true (a running op is not
        touched): each becomes 'cancelled' with its ``done`` set, and is NOT
        delivered. Returns how many were dropped. ``pred`` runs under the lane's
        lock: keep it cheap and never call back into the lane."""
        with self._cond:
            keep: deque[LaneOp] = deque()
            gone: list[LaneOp] = []
            for q in self._queue:
                (gone if pred(q) else keep).append(q)
            self._queue = keep
            for q in gone:
                q.state = CANCELLED
                q.done.set()
        return len(gone)

    def close(self) -> None:
        """Accept no more ops. What is queued still runs; once drained the lane
        becomes 'closed', ``closed_event`` is set and ``deliver(lane, None)`` is
        called (here, when the lane is already idle). Idempotent."""
        finalize = False
        with self._cond:
            if self._closed:
                return
            self._closed = True
            if self.thread is not None:
                self._cond.notify_all()          # it drains, then finalizes
            elif self._queue:                    # only after a lane thread died: drain
                self._start_thread()
            else:
                finalize = self._mark_closed()   # idle: closed at once
        if finalize:
            self._safe_deliver(None)

    def run_sync(self, op: LaneOp, timeout: float) -> "tuple[bool, str]":
        """Run ``op`` as a sync op (never merged; a barrier) and wait for it, at most
        ``timeout`` seconds, and never past ``op.deadline``: (True, '') when it
        succeeded, else (False, why). Waits on ``op.done`` (a threading.Event), so no
        Qt event loop is needed. Called on the lane's own thread (a re-entrant call
        from a driver or script) it runs inline instead of queueing behind itself.
        When the wait ends first, the op is withdrawn if it has not started:
        (False, EXPIRED_DETAIL) when its deadline ended the wait, else (False,
        'timed out after Ns waiting for the device — not applied'). One already
        running may still apply: (False, 'timed out after Ns — still executing,
        may yet apply'). A failed op gives (False, its error); a cancelled one
        (device removed) (False, its error or 'device removed')."""
        op.sync = True
        if self.on_lane_thread():
            op.state = RUNNING
            self._execute(op)
        else:
            wait, expiring = timeout, False
            if op.deadline is not None:
                left = max(0.0, op.deadline - time.monotonic())
                if left < timeout:
                    wait, expiring = left, True
            self.submit(op)
            if not op.done.wait(wait):
                if self.cancel(lambda o: o is op):
                    if expiring:
                        return False, EXPIRED_DETAIL
                    return False, (f"timed out after {wait:.3g}s waiting for the device "
                                   "— not applied")
                if not op.done.is_set():         # (it may have finished just now)
                    return False, (f"timed out after {wait:.3g}s — still executing, "
                                   "may yet apply")
        if op.state == DONE:
            return True, ""
        if op.state == CANCELLED:
            return False, op.error or "device removed"
        return False, op.error or "failed"

    # -- thread ---------------------------------------------------------------
    def on_lane_thread(self) -> bool:
        """True when called from this lane's own thread."""
        return threading.current_thread() is self.thread

    def join(self, timeout: Optional[float] = None) -> bool:
        """Wait up to ``timeout`` seconds for the lane thread to exit; True when no
        lane thread is running any more. Without close() an idle thread only exits
        after ``idle_exit``."""
        t = self.thread
        if t is None:
            return True
        if t is threading.current_thread():
            return False                         # a thread cannot join itself
        t.join(timeout)
        return not t.is_alive()

    def _start_thread(self) -> None:
        """Under the lock: start the lane thread (none is running)."""
        t = threading.Thread(target=self._loop, name=f"devlane-{self.name}", daemon=True)
        self.thread = t
        t.start()

    def _loop(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                op = self._next()
                if op is None:
                    return
                self._execute(op)
        finally:
            with self._cond:                     # closed (or an unexpected exit,
                if self.thread is me:            # after which submit() starts a
                    self.thread = None           # fresh thread)

    def _next(self) -> Optional[LaneOp]:
        """The next op to run (now 'running'), or None when this thread exits: idle
        for ``idle_exit`` seconds, or the lane closed and drained (finalized here)."""
        finalize = False
        with self._cond:
            deadline = time.monotonic() + self.idle_exit
            while True:
                if self._queue:
                    op = self._queue.popleft()
                    op.state = RUNNING
                    return op
                if self._closed:
                    # drained: finalize. self.thread stays set until _loop exits,
                    # so join() also waits out the deliver(None) below.
                    finalize = self._mark_closed()
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.thread = None           # idle exit; submit() restarts one
                    return None
                self._cond.wait(remaining)
        if finalize:
            self._safe_deliver(None)
        return None

    def _execute(self, op: LaneOp) -> None:
        if op.deadline is not None and time.monotonic() > op.deadline:
            op.error = EXPIRED_DETAIL            # checked right before the device call
            op.state = FAILED
            op.done.set()
            self._safe_deliver(op)
            return
        try:
            op.result = op.run(op)
        except Exception as exc:                 # noqa: BLE001 — reported via the op
            op.error = str(exc) or type(exc).__name__
            op.state = FAILED
        else:
            op.state = DONE
        op.done.set()
        self._safe_deliver(op)

    def _mark_closed(self) -> bool:
        """Under the lock: mark the drained, closed lane 'closed' once. True the first
        time (the caller then delivers None, outside the lock)."""
        if self._finalized:
            return False
        self._finalized = True
        self.lifecycle = "closed"
        self.closed_event.set()
        return True

    def _safe_deliver(self, op: Optional[LaneOp]) -> None:
        try:
            self._deliver(self, op)
        except Exception:                        # noqa: BLE001 — never kill the lane
            log.exception("device lane %s: deliver failed", self.name)
