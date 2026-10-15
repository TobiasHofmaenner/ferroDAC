"""TaskRunner + async park/scrub replay (DESIGN §21.3).

Pins: worker fn runs off the GUI thread; progress/finished/failed are delivered
ON the GUI thread; cancellation is cooperative and emits neither finished nor
failed; exclusive keys supersede/reject; and the ReplayController's async load
delivers the window's readings to a GUI-lane sink via the GUI-marshalled pump
(headless byte-identical to the synchronous path).
"""
import threading
import time

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui         # touches Qt (qapp) — runs in the UI CI job


def _process(qapp, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def test_run_task_uses_default_runner_then_falls_back(qapp):
    """run_task() routes to the installed TaskRunner (for dialogs deep in the tree),
    and runs synchronously when none is set (headless / dialog without a runner)."""
    from ferrodac.ui.tasks import (TaskRunner, run_task, set_default_runner)
    # no runner → synchronous fallback (on_done called inline)
    set_default_runner(None)
    out = {}
    assert run_task(lambda ctx: 7, title="t", on_done=lambda r: out.__setitem__("r", r)) is None
    assert out["r"] == 7
    # error path in the fallback
    err = {}
    run_task(lambda ctx: (_ for _ in ()).throw(ValueError("x")),
             title="t", on_error=lambda m: err.__setitem__("m", m))
    assert "x" in err["m"]
    # with a runner → routed to it (async)
    runner = TaskRunner()
    set_default_runner(runner)
    got = {}
    run_task(lambda ctx: 9, title="t", on_done=lambda r: got.__setitem__("r", r))
    assert _process(qapp, lambda: "r" in got)
    assert got["r"] == 9
    runner.shutdown()
    set_default_runner(None)


def test_worker_runs_off_gui_delivers_on_gui(qapp):
    from ferrodac.ui.tasks import TaskRunner
    main = threading.get_ident()
    runner = TaskRunner()
    seen = {}

    def work(ctx):
        seen["work_thread"] = threading.get_ident()
        ctx.progress(0.5, "half")
        return 42

    def done(res):
        seen["done_thread"] = threading.get_ident()
        seen["result"] = res

    runner.run(work, title="t", on_done=done)
    assert _process(qapp, lambda: "result" in seen)
    assert seen["work_thread"] != main            # fn ran off the GUI thread
    assert seen["done_thread"] == main            # callback on the GUI thread
    assert seen["result"] == 42
    runner.shutdown()


def test_progress_carries_eta_on_gui(qapp):
    from ferrodac.ui.tasks import TaskRunner
    runner = TaskRunner()
    updates = []
    gate = threading.Event()

    def work(ctx):
        ctx.progress(0.1, "start")
        gate.wait(5)
        ctx.progress(0.5, "mid")
        return None

    task = runner.run(work, title="t")
    task.progress.connect(lambda f, d, eta: updates.append((f, d, eta)))
    assert _process(qapp, lambda: len(updates) >= 1)
    time.sleep(1.1)                               # let elapsed exceed the ETA floor
    gate.set()
    assert _process(qapp, lambda: len(updates) >= 2)
    assert updates[0][0] == 0.1 and updates[0][1] == "start"
    assert any(u[2] is not None for u in updates)  # an ETA was extrapolated
    runner.shutdown()


def test_cancel_is_cooperative_no_finished(qapp):
    from ferrodac.ui.tasks import TaskRunner
    runner = TaskRunner()
    flags = {"finished": False, "ended": False, "ran": 0}

    def work(ctx):
        for _ in range(1000):
            ctx.check()                           # raises TaskCancelled when cancelled
            flags["ran"] += 1
            time.sleep(0.005)
        return "done"

    task = runner.run(work, title="t", cancellable=True,
                      on_done=lambda _r: flags.__setitem__("finished", True))
    runner.task_ended.connect(lambda _t: flags.__setitem__("ended", True))
    assert _process(qapp, lambda: flags["ran"] > 0)
    task.cancel()
    assert _process(qapp, lambda: flags["ended"])
    assert not flags["finished"]                  # cancelled → no finished callback
    runner.shutdown()


def test_exclusive_supersede_and_reject(qapp):
    from ferrodac.ui.tasks import TaskRunner
    runner = TaskRunner()
    gate = threading.Event()
    cancelled_first = threading.Event()

    def slow(ctx):
        while not ctx.cancelled:
            if gate.wait(0.02):
                return "a"
        cancelled_first.set()
        raise _cancel()

    def _cancel():
        from ferrodac.ui.tasks import TaskCancelled
        return TaskCancelled()

    first = runner.run(slow, title="first", cancellable=True, exclusive="k")
    assert first is not None
    # reject: a second with the same key while busy returns None
    rejected = runner.run(lambda c: "b", title="second", exclusive="k",
                          on_busy="reject")
    assert rejected is None
    # supersede: cancels the first, starts a third
    third = runner.run(lambda c: "c", title="third", exclusive="k",
                       on_busy="supersede")
    assert third is not None
    assert _process(qapp, lambda: cancelled_first.is_set())
    runner.shutdown()


def test_failure_delivers_error_not_finished(qapp):
    from ferrodac.ui.tasks import TaskRunner
    runner = TaskRunner()
    out = {}

    def boom(ctx):
        raise ValueError("nope")

    runner.run(boom, title="t",
               on_done=lambda r: out.__setitem__("done", r),
               on_error=lambda m: out.__setitem__("err", m))
    assert _process(qapp, lambda: "err" in out)
    assert "nope" in out["err"] and "done" not in out
    runner.shutdown()


def test_replay_async_load_matches_sync(qapp, tmp_path):
    """The async park path delivers exactly the window's readings to a GUI-lane
    sink — same set the synchronous path produces — via the GUI-marshalled pump."""
    from ferrodac.core.engine import Engine
    from ferrodac.store import ReplayController, TimeContext, ZarrStore
    from ferrodac.ui.tasks import GuiBridge, TaskRunner

    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/ch", name="ch")
    import numpy as np
    t = 1000.0 + np.arange(500) * 0.1
    st.append("dev/ch", t, np.arange(500, dtype="f8"), epoch="e1")

    engine = Engine()
    runner = TaskRunner()
    bridge = GuiBridge()
    got = []
    rc = ReplayController(
        engine, st, TimeContext(),
        sources=lambda: ["dev/ch"], reader=st,
        runner=runner, gui_pump=bridge.post_and_wait)
    rc.bus.subscribe(lambda batch: got.extend(r.value for r in batch))

    rc.tc.park_window(1000.0, 1050.0)             # park → async re-stream of [t0,t1]
    assert _process(qapp, lambda: len(got) >= 500, timeout=10.0)
    assert sorted(got) == list(range(500))        # every sample, once
    rc.stop()
    runner.shutdown()
    engine.shutdown()


def test_replay_loading_and_private_exclusive_key(qapp, tmp_path):
    """ui-charts-2: `loading` is True from the park until the off-thread load has
    finished, so the recording plot export can wait for it. A second controller on
    a PRIVATE TimeContext (the export) loads under its own task key: the shared
    controller's load and its load never supersede each other."""
    import numpy as np
    from ferrodac.core.engine import Engine
    from ferrodac.store import ReplayController, TimeContext, ZarrStore
    from ferrodac.ui.tasks import GuiBridge, TaskRunner

    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/ch", name="ch")
    t = 1000.0 + np.arange(500) * 0.1
    st.append("dev/ch", t, np.arange(500, dtype="f8"), epoch="e1")

    engine = Engine()
    runner = TaskRunner()
    bridge = GuiBridge()
    shared, private = [], []
    rc = ReplayController(engine, st, TimeContext(), sources=lambda: ["dev/ch"],
                          reader=st, runner=runner, gui_pump=bridge.post_and_wait)
    pc = ReplayController(None, st, TimeContext(), sources=lambda: ["dev/ch"],
                          reader=st, runner=runner, gui_pump=bridge.post_and_wait,
                          exclusive="plot-render")
    rc.bus.subscribe(lambda batch: shared.extend(r.value for r in batch))
    pc.bus.subscribe(lambda batch: private.extend(r.value for r in batch))
    assert not rc.loading and not pc.loading

    rc.tc.park_window(1000.0, 1050.0)
    pc.tc.park_window(1000.0, 1050.0)             # one key would cancel the first
    assert rc.loading and pc.loading
    assert len(runner.active()) == 2
    assert not any(task._cancel.is_set() for task in runner.active())
    assert _process(qapp, lambda: not rc.loading and not pc.loading, timeout=10.0)
    assert sorted(shared) == list(range(500))     # both loads ran to the end
    assert sorted(private) == list(range(500))
    rc.stop()
    pc.stop()
    runner.shutdown()
    engine.shutdown()

def test_playback_advances_incrementally(qapp, tmp_path):
    """Pressing play must NOT re-stream (and re-clear) the whole window every frame
    — each play-step streams only the newly-entered slice. Regression: play used to
    flash a 'Loading history' task 20×/s and reload all the data."""
    import numpy as np

    from ferrodac.core.engine import Engine
    from ferrodac.store import ReplayController, TimeContext, ZarrStore

    st = ZarrStore(str(tmp_path / "s.zarr"))
    st.add_source("dev/ch", name="ch")
    t = 1000.0 + np.arange(2000) * 0.1            # 200 s of 10 Hz data
    st.append("dev/ch", t, np.arange(2000, dtype="f8"), epoch="e1")

    engine = Engine()
    resets = {"n": 0}
    got = []
    tc = TimeContext(width=10.0, now_fn=lambda: 1200.0)   # "now" past the data
    rc = ReplayController(
        engine, st, tc, sources=lambda: ["dev/ch"], reader=st,
        on_reset=lambda: resets.__setitem__("n", resets["n"] + 1))
    rc.bus.subscribe(lambda batch: got.extend(r.value for r in batch))

    rc.tc.park_window(1000.0, 1010.0)             # park a 10 s window (1 full render)
    assert resets["n"] == 1
    got.clear()
    rc.tc.playing = True                           # start playing
    for _ in range(20):                            # 20 play frames
        rc.tc.tick_play(0.5)                        # head walks +0.5 s each frame
    # incremental: NO extra clears, and only the newly-entered ~10 s of data streamed
    assert resets["n"] == 1, "playback re-cleared the panels (not incremental)"
    assert 0 < len(got) < 400, f"streamed too much — not incremental ({len(got)})"
    assert got == sorted(got)                      # forward, in time order
    rc.stop()
    engine.shutdown()


# -- GuiBridge.post_and_wait: a timeout is an error, and the late call is cancelled ----
def _call_from_worker(fn):
    """Run fn() on a fresh worker thread (the GUI thread is this test's thread);
    return (thread, out) with out['v'] / out['exc'] filled when it finishes."""
    out = {}

    def run():
        try:
            out["v"] = fn()
        except Exception as exc:                    # noqa: BLE001 — record for asserts
            out["exc"] = exc

    th = threading.Thread(target=run)
    th.start()
    return th, out


def test_post_and_wait_strict_returns_result_and_reraises(qapp):
    """reraise=True, GUI responsive: fn()'s result comes back and its exception is
    re-raised on the caller's thread (the control-surface contract)."""
    from ferrodac.ui.tasks import GuiBridge
    bridge = GuiBridge()
    th, out = _call_from_worker(lambda: bridge.post_and_wait(lambda: 42, reraise=True))
    assert _process(qapp, lambda: not th.is_alive())
    assert out == {"v": 42}

    def boom():
        raise ValueError("handler failed")
    th, out = _call_from_worker(lambda: bridge.post_and_wait(boom, reraise=True))
    assert _process(qapp, lambda: not th.is_alive())
    assert isinstance(out.get("exc"), ValueError)


def test_post_and_wait_timeout_raises_and_late_call_is_skipped(qapp):
    """Regression: a GUI stall past the timeout used to return None (the control
    surface answered 200 null) and the queued verb then ran LATE anyway, so a client
    retry doubled a sink.set / record.start. Now the caller gets a TimeoutError marked
    may_yet_apply=False, and the cancel token makes the GUI side SKIP the late call."""
    from ferrodac.ui.tasks import GuiBridge
    bridge = GuiBridge()
    ran = []
    th, out = _call_from_worker(lambda: bridge.post_and_wait(
        lambda: ran.append(1) or "late", timeout=0.2, reraise=True))
    th.join(5.0)                  # the GUI thread (this one) is stalled: no event processing
    assert not th.is_alive()
    exc = out.get("exc")
    assert isinstance(exc, TimeoutError), f"timeout was not an error: {out}"
    assert exc.may_yet_apply is False
    _process(qapp, lambda: False, timeout=0.3)      # the GUI recovers and drains its queue
    assert ran == [], "the timed-out call still executed late"


def test_post_and_wait_timeout_while_running_reports_may_yet_apply(qapp):
    """If the GUI thread had already STARTED the call when the caller gave up, it can't
    be cancelled: the caller gets may_yet_apply=True (state unknown — check before a
    retry) and the call runs to completion rather than being interrupted."""
    from ferrodac.ui.tasks import GuiBridge
    bridge = GuiBridge()
    ran = []

    def slow():
        time.sleep(1.0)               # the GUI is inside the call when the caller times out
        ran.append(1)
        return "done"
    th, out = _call_from_worker(lambda: bridge.post_and_wait(slow, timeout=0.3,
                                                             reraise=True))
    assert _process(qapp, lambda: ran, timeout=5.0)
    th.join(5.0)
    exc = out.get("exc")
    assert isinstance(exc, TimeoutError), f"timeout was not an error: {out}"
    assert exc.may_yet_apply is True
    assert ran == [1]


def test_post_and_wait_pacing_mode_still_runs_late(qapp):
    """reraise=False is the replay pump's PACING mode: a timeout returns None (the
    worker just stops waiting) and the queued drain still runs late — cancelling it
    could strand the final chunk in the bus. Pinned so the strict mode can't leak."""
    from ferrodac.ui.tasks import GuiBridge
    bridge = GuiBridge()
    ran = []
    th, out = _call_from_worker(lambda: bridge.post_and_wait(
        lambda: ran.append(1), timeout=0.2))
    th.join(5.0)                  # GUI stalled past the timeout
    assert not th.is_alive() and out == {"v": None}
    assert _process(qapp, lambda: ran == [1], timeout=2.0)
