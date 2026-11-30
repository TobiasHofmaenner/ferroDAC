"""DeviceLane (core.devicelane): one ordered, conflating work lane per device.

Qt-free. Each test first submits a GATE op whose run blocks on an Event, waits until
the lane thread is inside it, then submits the ops under test, so they all sit in
the queue together and the conflation rules are exercised deterministically. The
ops record what they ran; the gate is then opened and the last op waited on.
"""
import threading
import time

from ferrodac.core.devicelane import (
    CANCELLED,
    DONE,
    FAILED,
    MERGE_NONE,
    MERGE_SETPOINT,
    MERGE_TAIL,
    DeviceLane,
    LaneOp,
)


class _Harness:
    def __init__(self, **kw):
        self.ran: list = []
        self.delivered: list = []
        self.lane = DeviceLane(object(), self._deliver, name="t", **kw)
        self.gate = threading.Event()
        self.entered = threading.Event()

    def _deliver(self, lane, op):
        assert lane is self.lane
        self.delivered.append(op)

    def open_gate_op(self):
        def run(op):
            self.ran.append("gate")
            self.entered.set()
            self.gate.wait(5)
        op = self.lane.submit(LaneOp("connect", run=run))
        assert self.entered.wait(2), "the lane never started the gate op"
        return op

    def _record(self, op):
        self.ran.append((op.sink_id, op.value))

    def write(self, sink, value, merge, **kw):
        return self.lane.submit(LaneOp("write", run=self._record, sink_id=sink,
                                       value=value, merge=merge, **kw))


def test_setpoint_burst_conflates_to_latest():
    h = _Harness()
    h.open_gate_op()
    last = None
    for v in range(1, 101):
        last = h.write("A", v, MERGE_SETPOINT)
    h.gate.set()
    assert last.done.wait(2)
    assert h.ran == ["gate", ("A", 100)]
    assert last.state == DONE
    h.lane.close()


def test_setpoints_merge_across_other_setpoints():
    h = _Harness()
    h.open_gate_op()
    h.write("A", 1, MERGE_SETPOINT)
    h.write("B", 1, MERGE_SETPOINT)
    h.write("A", 2, MERGE_SETPOINT)
    last = h.write("B", 2, MERGE_SETPOINT)
    h.gate.set()
    assert last.done.wait(2)
    assert h.ran == ["gate", ("A", 2), ("B", 2)]
    h.lane.close()


def test_barriers_are_never_crossed():
    h = _Harness()
    h.open_gate_op()
    h.write("A", 1, MERGE_SETPOINT)
    h.write("T", "on", MERGE_TAIL)
    h.write("A", 2, MERGE_SETPOINT)             # T is a barrier: appended
    h.write("Z", None, MERGE_NONE)              # an action
    last = h.write("A", 3, MERGE_SETPOINT)      # Z is a barrier: appended
    h.gate.set()
    assert last.done.wait(2)
    assert h.ran == ["gate", ("A", 1), ("T", "on"), ("A", 2), ("Z", None), ("A", 3)]
    h.lane.close()


def test_toggle_tail_dedup_only():
    h = _Harness()
    h.open_gate_op()
    h.write("T", "on", MERGE_TAIL)
    h.write("T", "off", MERGE_TAIL)             # the tail: merges
    last = h.write("T", "on", MERGE_TAIL)       # still the tail: merges
    h.gate.set()
    assert last.done.wait(2)
    assert h.ran == ["gate", ("T", "on")]

    h2 = _Harness()
    h2.open_gate_op()
    h2.write("T", "on", MERGE_TAIL)
    h2.write("A", 1, MERGE_SETPOINT)
    last = h2.write("T", "off", MERGE_TAIL)     # not the tail: appended, nothing reordered
    h2.gate.set()
    assert last.done.wait(2)
    assert h2.ran == ["gate", ("T", "on"), ("A", 1), ("T", "off")]
    h.lane.close()
    h2.lane.close()


def test_sync_ops_never_merge():
    h = _Harness()
    h.open_gate_op()
    h.write("A", 1, MERGE_SETPOINT)
    sync = h.write("A", 2, MERGE_SETPOINT, sync=True)   # not waited on
    last = h.write("A", 3, MERGE_SETPOINT)
    assert sync is not last
    h.gate.set()
    assert last.done.wait(2)
    assert h.ran == ["gate", ("A", 1), ("A", 2), ("A", 3)]
    h.lane.close()


def test_bound_rejects_overflow_writes_not_lifecycle():
    h = _Harness(max_pending=3)
    h.open_gate_op()
    writes = [h.write("Z", None, MERGE_NONE) for _ in range(4)]
    rejected = writes[3]
    assert rejected.state == FAILED and rejected.done.is_set()
    assert "device busy" in rejected.error and "3 commands pending" in rejected.error
    assert rejected in h.delivered                       # delivered at once
    connect = h.lane.submit(LaneOp("connect", run=lambda op: h.ran.append("connect")))
    assert connect.state != FAILED                       # lifecycle: never rejected
    h.gate.set()
    assert connect.done.wait(2)
    assert connect.state == DONE
    assert h.ran == ["gate", ("Z", None), ("Z", None), ("Z", None), "connect"]
    h.lane.close()


def test_idle_exit_and_restart():
    h = _Harness(idle_exit=0.05)
    first = h.write("A", 1, MERGE_SETPOINT)
    assert first.done.wait(2)
    time.sleep(0.2)
    assert h.lane.thread is None                         # exited while idle
    second = h.write("A", 2, MERGE_SETPOINT)             # restarts a thread
    assert second.done.wait(2)
    assert h.ran == [("A", 1), ("A", 2)]
    h.lane.close()


def test_cancel_and_close():
    h = _Harness()
    gate = h.open_gate_op()
    dropped = h.write("Z", 1, MERGE_NONE)
    kept = h.write("Z", 2, MERGE_NONE)
    assert h.lane.cancel(lambda o: o is dropped) == 1
    assert dropped.state == CANCELLED and dropped.done.is_set()
    h.lane.close()
    late = h.write("Z", 3, MERGE_NONE)                   # after close: cancelled
    assert late.state == CANCELLED and late.error == "device removed"
    assert late.done.is_set()
    assert not h.lane.closed_event.is_set()              # still draining
    h.gate.set()
    assert h.lane.closed_event.wait(2)
    assert h.lane.lifecycle == "closed"
    assert h.lane.join(2)                                # exits after deliver(None)
    assert h.lane.thread is None
    assert h.ran == ["gate", ("Z", 2)]                   # the kept op ran, then closed
    assert h.delivered == [gate, kept, None]             # cancelled ops never delivered
    assert dropped not in h.delivered and late not in h.delivered


def test_close_of_an_idle_lane_reports_closed_at_once():
    h = _Harness()
    h.lane.close()
    assert h.lane.closed_event.is_set() and h.lane.lifecycle == "closed"
    assert h.delivered == [None]
    h.lane.close()                                       # idempotent
    assert h.delivered == [None]


def test_failed_op_reports_error_and_lane_keeps_running():
    h = _Harness()

    def boom(op):
        raise RuntimeError("port gone")
    bad = h.lane.submit(LaneOp("write", run=boom, sink_id="A", value=1))
    good = h.write("A", 2, MERGE_SETPOINT)
    assert good.done.wait(2)
    assert bad.state == FAILED and bad.error == "port gone"
    assert good.state == DONE
    h.lane.close()
    assert h.lane.join(2)
    assert h.delivered == [bad, good, None]              # failures are delivered too


def test_run_sync_waits_and_runs_inline_on_the_lane_thread():
    h = _Harness()
    inner = {}

    def outer(op):
        # a re-entrant sync call from the lane thread must not queue behind itself
        inner["r"] = h.lane.run_sync(
            LaneOp("write", run=h._record, sink_id="B", value=7), 1.0)
    assert h.lane.run_sync(LaneOp("restore", run=outer), 2.0) == (True, "")
    assert inner["r"] == (True, "")
    assert h.ran == [("B", 7)]

    def boom(op):
        raise ValueError("nope")
    assert h.lane.run_sync(LaneOp("write", run=boom, sink_id="A"), 2.0) == (False, "nope")
    h.lane.close()


def test_run_sync_timeout_withdraws_an_op_that_has_not_started():
    h = _Harness()
    h.open_gate_op()
    op = LaneOp("write", run=h._record, sink_id="A", value=1)
    ok, why = h.lane.run_sync(op, 0.05)
    assert not ok and "not applied" in why
    assert op.state == CANCELLED
    h.gate.set()
    h.lane.close()
    assert h.lane.join(2)
    assert h.ran == ["gate"]                             # the withdrawn op never ran


def test_op_past_its_deadline_is_not_run():
    """An op whose deadline (a remote command's TTL) has passed by the time the lane
    reaches it is not run: it fails with 'expired, not applied' and is delivered. One
    whose deadline is still ahead runs as usual."""
    h = _Harness()
    h.open_gate_op()
    late = h.write("A", 1, MERGE_NONE, deadline=time.monotonic() + 0.05)
    fine = h.write("B", 2, MERGE_NONE, deadline=time.monotonic() + 30)
    time.sleep(0.1)                                      # A's deadline passes in the queue
    h.gate.set()
    assert fine.done.wait(2)
    assert late.state == FAILED and late.error == "expired, not applied"
    assert fine.state == DONE
    assert h.ran == ["gate", ("B", 2)]                   # A never reached the device
    h.lane.close()
    assert h.lane.join(2)
    assert h.delivered[1:] == [late, fine, None]


def test_run_sync_wait_ends_at_the_deadline():
    """run_sync waits no longer than the op's deadline: a sync op still queued then is
    withdrawn and reported 'expired, not applied', even with a longer timeout."""
    h = _Harness()
    h.open_gate_op()
    op = LaneOp("write", run=h._record, sink_id="A", value=1,
                deadline=time.monotonic() + 0.1)
    t0 = time.monotonic()
    assert h.lane.run_sync(op, 30.0) == (False, "expired, not applied")
    assert time.monotonic() - t0 < 2.0
    assert op.state == CANCELLED
    h.gate.set()
    h.lane.close()
    assert h.lane.join(2)
    assert h.ran == ["gate"]
