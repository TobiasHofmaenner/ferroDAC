"""ProcedureRunner (DESIGN §18.4 "Triggers", "Runs"): dedupe and the per-machine run
log, moved and deleted trigger tags, watch windows and targeting, the per-instance
queue, cancel, interrupted-at-startup, skipped-while-inactive, predicates that fail,
thresholds live, timeouts as results, code errors, trust, and Build report."""

from __future__ import annotations

import json
import os
import textwrap
import threading
import time

import numpy as np
import procedures_fakes as F
import pytest
from procedures_fakes import T0, FakeServices, make_tag, wait_for

from ferrodac.procedures import contract, docsection
from ferrodac.procedures.runner import InstanceSpec, ProcedureRunner, RunLog, Status

KEY = "dev1/p"

PROBE = '''\
"""Probe procedure for the runner tests."""
ID = "probe"
TITLE = "Probe"
HEADING = "Probes"
SINKS = {"pressure": {"unit": "mbar", "label": "Pressure"}}
PARAMS = {"threshold": 1.0}

import procedures_fakes as F
from ferrodac.procedures import on_tag, on_recording, on_span

@on_tag(kind="probe")
def run(ctx, ev):
    F.CALLS.append(("tag", ctx.instance.id, ev.id, ev.t))
    gate = F.GATES.get(ctx.instance.id)
    if gate is not None:
        while not gate.wait(0.01):
            ctx.check()
    ctx.report(text="probe {{ event.id }} at {{ event.t }}")
    ctx.tag(ev.t, "probe result")

@on_recording()
def rec(ctx, ev):
    F.CALLS.append(("rec", ctx.instance.id, ev.id, ev.t_end))

@on_span()
def window(ctx, ev):
    F.CALLS.append(("span", ctx.instance.id, ev.t0, ev.t1))
'''


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    F.CALLS.clear()
    F.GATES.clear()
    yield
    for g in F.GATES.values():
        g.set()


def write_proc(proj, name, text, trust=True):
    path = os.path.join(proj, "procedures", name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(text))
    if trust:
        contract.trust(path)
    return path


def spec(proj, path, pid="A", **kw):
    base = dict(id=pid, name=f"Probe {pid}", template_path=path, template_id="probe",
                bindings={"pressure": KEY}, project_id="proj1", project_path=proj,
                project_span=(T0 - 1000, None), project_name="Proj")
    base.update(kw)
    return InstanceSpec(**base)


@pytest.fixture
def rig(tmp_path):
    proj = str(tmp_path / "proj")
    os.makedirs(proj)
    svc = FakeServices()
    path = write_proc(proj, "probe.py", PROBE)
    runner = ProcedureRunner(svc, clock=svc.clock)
    yield proj, svc, runner, path
    runner.shutdown(timeout=2.0)


def start(runner, specs, enable=()):
    runner.set_instances(specs)
    for pid in enable:
        runner.set_enabled(pid, True)
    assert runner.wait_idle()


def feed(runner, tag, local=True, removed=False):
    runner.feed_tag(tag, local, removed)
    assert runner.wait_idle()


def calls(kind="tag"):
    return [c for c in F.CALLS if c[0] == kind]


def runlog(proj):
    with open(os.path.join(proj, "procedures", "local.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_tag_runs_once_moved_reruns_deleted_orphans(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    tag = make_tag("t1", T0, "probe")
    feed(runner, tag)
    assert len(calls()) == 1
    feed(runner, make_tag("t1", T0, "probe", label="renamed"))      # label edit: no rerun
    assert len(calls()) == 1
    st = runner.state("A")
    assert st.status == Status.OK and st.last_result["result"] == "ok"
    results = svc.results()
    assert len(results) == 1
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    assert "## Probes" in doc and f"probe t1 at {T0}" in doc
    feed(runner, make_tag("t1", T0 + 30, "probe"))                  # moved: runs again
    assert len(calls()) == 2
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    assert f"at {T0 + 30}" in doc and f"at {T0}\n" not in doc        # same block replaced
    assert len(svc.results()) == 1 and svc.results()[0].t == T0 + 30  # same result tag
    assert svc.commits and svc.commits[-1][0] == proj
    feed(runner, make_tag("t1", T0 + 30, "probe", deleted=True), removed=True)
    st = runner.state("A")
    assert st.orphaned == ["t1"]
    assert all(r.get("orphaned") for r in runlog(proj)["runs"].values())


def test_moving_a_tag_back_runs_it_again(rig):
    """T0 -> T0+30 -> T0: the latest run of the event was at T0+30, so the move back
    is a new measurement again and the block shows T0 (not the stale T0+30)."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    for t in (T0, T0 + 30, T0):
        feed(runner, make_tag("t1", t, "probe"))
    assert [c[3] for c in calls()] == [T0, T0 + 30, T0]
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    assert f"probe t1 at {T0}\n" in doc and f"at {T0 + 30}" not in doc
    assert [m.t for m in svc.results()] == [T0]
    svc.put_tag(make_tag("t1", T0, "probe"))
    svc.clock.set(T0 + 1000)
    out = runner.build_report((T0 - 10, T0 + 100), timeout=10)       # current position: done
    assert [(o.event_id, o.status) for o in out if o.event_id == "t1"] == [("t1", "skipped")]


def test_interrupted_runs_are_visible_and_run_again(rig):
    """Disable mid-run: the run is 'interrupted' (not a silent 'cancelled'), the
    card says so, and the next firing of the same event and Build report run it."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("i1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.set_enabled("A", False)
    assert runner.wait_idle()
    assert [r["status"] for r in runlog(proj)["runs"].values()] == ["interrupted"]
    runner.set_enabled("A", True)
    assert runner.wait_idle()
    assert runner.state("A").status == Status.INTERRUPTED
    F.GATES["A"].set()
    feed(runner, make_tag("i1", T0, "probe", label="edited"))       # same event fires again
    assert len(calls()) == 2 and runner.state("A").status == Status.OK
    # a restart after an interrupted run: the card shows it, Build report runs it
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("i2", T0 + 1, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.set_enabled("A", False)
    assert runner.wait_idle()
    F.GATES["A"].set()
    r2 = ProcedureRunner(svc, clock=svc.clock)
    try:
        start(r2, [spec(proj, path)], enable=["A"])
        assert r2.state("A").status == Status.INTERRUPTED
        svc.put_tag(make_tag("i2", T0 + 1, "probe"))
        svc.clock.set(T0 + 1000)
        out = r2.build_report((T0 - 10, T0 + 100), timeout=10)
        assert {o.event_id: o.status for o in out}["i2"] == "done"
    finally:
        r2.shutdown()


def test_build_report_reruns_a_failed_event_once_fixed(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "broken.py", BROKEN)
    start(runner, [spec(proj, path, bindings={})], enable=["A"])
    feed(runner, make_tag("f1", T0, "broken", label="fail"))
    assert runner.state("A").status == Status.ERROR
    write_proc(proj, "broken.py", BROKEN.replace('raise KeyError("missing thing")', 'pass'))
    svc.put_tag(make_tag("f1", T0, "broken", label="fail"))
    svc.clock.set(T0 + 1000)
    out = runner.build_report((T0 - 10, T0 + 100), timeout=10)
    assert [(o.event_id, o.status) for o in out] == [("f1", "done")]
    assert runner.wait_idle() and runner.state("A").status == Status.OK


def test_enabled_is_per_machine_and_persisted(rig, tmp_path):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)])
    assert runner.state("A").status == Status.DISABLED
    runner.set_enabled("A", True)
    assert runner.wait_idle()
    assert runlog(proj)["enabled"] == {"A": True}
    r2 = ProcedureRunner(svc, clock=svc.clock)
    try:
        start(r2, [spec(proj, path)])
        assert r2.state("A").enabled
    finally:
        r2.shutdown()


def test_windows_targeting_and_origins(rig):
    proj, svc, runner, path = rig
    win = {"t0": T0 + 100, "t1": T0 + 200}
    start(runner, [spec(proj, path, "A", watch=win), spec(proj, path, "B", watch=win)],
          enable=["A", "B"])
    feed(runner, make_tag("dev-out", T0, "probe", origin_kind="device"))
    assert calls() == []
    feed(runner, make_tag("dev-in", T0 + 150, "probe", origin_kind="device"))
    assert sorted(c[1] for c in calls()) == ["A", "B"]                # untargeted: both
    feed(runner, make_tag("user-old", T0 - 5000, "probe"))           # user: always
    assert len(calls()) == 4
    feed(runner, make_tag("aimed", T0 - 5000, "probe", refs=["procedure:B"]))
    assert [c[1] for c in calls()[4:]] == ["B"]                      # targeted: only B
    feed(runner, make_tag("hub", T0 + 150, "probe"), local=False)    # hub arrival: never
    assert len(calls()) == 5
    # not even when aimed here: the run it records happened on the other machine
    feed(runner, make_tag("hub-aimed", T0 + 150, "probe", refs=["procedure:A"]), local=False)
    assert len(calls()) == 5


def test_run_now_is_targeted_and_bypasses_dedupe(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path, watch={"t0": T0, "t1": T0 + 10})], enable=["A"])
    rid = runner.run_now("A", t=T0 - 99_999)                         # far outside the window
    out = runner.wait_run(rid, timeout=5)
    assert out is not None and out[0].status == "done"
    trig = [m for m in svc.tags.values() if m.kind == "probe"]
    assert len(trig) == 1 and trig[0].refs == ["procedure:A"] and trig[0].t == T0 - 99_999
    # the app echoes the created tag back: deduped against the finished run
    feed(runner, trig[0])
    assert len(calls()) == 1
    rid = runner.run_now("A", tag=trig[0])                           # Run again
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert len(calls()) == 2
    rid = runner.rerun("A", trig[0].id)
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert len(calls()) == 3
    with pytest.raises(contract.ProcedureError):
        runner.run_now("nope", t=T0)


def test_a_run_is_done_once_its_result_is_noted(rig, monkeypatch):
    """Whoever waits for a run may ask for its result, or for the same run again, at
    once. The run was done before the dispatcher had noted the result, so "run again"
    could answer "nothing has run yet" (seen once on a loaded CI runner)."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)])
    note = runner._job_done

    def late(job):
        time.sleep(0.2)                              # the dispatcher is busy
        note(job)
    monkeypatch.setattr(runner, "_job_done", late)
    rid = runner.run_now("A", t=T0)
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert runner.state("A").last_result["status"] == "done"


def test_nobody_waits_for_ever_when_the_result_cannot_be_noted(rig, monkeypatch):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)])
    monkeypatch.setattr(runner, "_note_result", lambda job: 1 / 0, raising=False)
    rid = runner.run_now("A", t=T0)
    assert runner.wait_run(rid, timeout=5)[0].status == "done"


def test_a_run_ends_for_those_who_wait_when_the_app_closes(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)])
    F.GATES["A"] = threading.Event()
    rid = runner.run_now("A", t=T0)
    assert wait_for(lambda: len(calls()) == 1)
    runner.shutdown(timeout=2.0)
    assert runner.wait_run(rid, timeout=5)[0].status in ("cancelled", "interrupted")


def test_queue_and_cancel(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("q1", T0, "probe"), True)
    runner.feed_tag(make_tag("q2", T0 + 1, "probe"), True)
    assert wait_for(lambda: (runner.state("A") or None) is not None
                    and runner.state("A").status == Status.RUNNING
                    and runner.state("A").queued == 1)
    F.GATES["A"].set()
    assert runner.wait_idle()
    assert [c[2] for c in calls()] == ["q1", "q2"]                   # one at a time, in order
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("q3", T0 + 2, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.set_enabled("A", False)                                   # cancels the run
    assert runner.wait_idle()
    recs = runlog(proj)["runs"]
    assert [r["status"] for r in recs.values() if r["event"]["id"] == "q3"] == ["interrupted"]


def test_interrupted_at_startup(tmp_path):
    proj = str(tmp_path / "p")
    rl = RunLog(proj)
    rl.start("A|e1|1|", {"instance": "A", "status": "started", "started": T0,
                         "event": {"type": "tag", "id": "e1", "t": T0}})
    again = RunLog(proj)
    assert again.get("A|e1|1|")["status"] == "interrupted"
    svc = FakeServices()
    path = write_proc(proj, "probe.py", PROBE)
    runner = ProcedureRunner(svc, clock=svc.clock)
    try:
        start(runner, [spec(proj, path)], enable=["A"])
        assert runner.state("A").status == Status.INTERRUPTED
    finally:
        runner.shutdown()


def test_shutdown_marks_stragglers_interrupted(rig):
    proj, svc, runner, path = rig
    src = PROBE.replace("        while not gate.wait(0.01):\n            ctx.check()",
                        "        gate.wait(30)")                       # ignores cancel
    path = write_proc(proj, "stubborn.py", src.replace('ID = "probe"', 'ID = "stub"'))
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("s1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.shutdown(timeout=0.2)
    assert [r["status"] for r in runlog(proj)["runs"].values()] == ["interrupted"]
    runner.feed_tag(make_tag("s2", T0, "probe"), True)                # ignored after shutdown


def test_skipped_while_disabled_then_run(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)])
    feed(runner, make_tag("k1", T0, "probe"))
    feed(runner, make_tag("k1", T0, "probe", label="edit"))           # same key: counted once
    st = runner.state("A")
    assert st.skipped == 1 and st.skipped_events[0]["id"] == "k1" and calls() == []
    runner.set_enabled("A", True)
    assert runner.wait_idle()
    assert calls() == []                                             # enabling scans nothing
    rid = runner.rerun("A", "k1")
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert runner.state("A").skipped == 0 and len(calls()) == 1


def test_recording_trigger(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("r1", T0, "recording"))
    assert calls("rec") == []
    feed(runner, make_tag("r1", T0, "recording", t_end=T0 + 60))
    assert calls("rec") == [("rec", "A", "r1", T0 + 60)]


SELF = '''\
ID = "selfish"
from ferrodac.procedures import on_tag
import procedures_fakes as F

@on_tag(kind="result")
def run(ctx, ev):
    F.CALLS.append(("tag", ctx.instance.id, ev.id, ev.t))
    ctx.tag(ev.t + 1, "my own result")
'''


def test_own_result_tags_are_not_redelivered(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "selfish.py", SELF)
    start(runner, [spec(proj, path, "A", bindings={})], enable=["A"])
    feed(runner, make_tag("seed", T0, "result"))
    assert len(calls()) == 1
    own = [m for m in svc.tags.values() if m.origin_id == "A"]
    assert len(own) == 1
    feed(runner, own[0])                                             # the app echoes it
    assert len(calls()) == 1


PRED = '''\
ID = "pred"
SINKS = {"pressure": {"unit": "mbar"}}
from ferrodac.procedures import on_event
import procedures_fakes as F

def bad(view, ev):
    raise ValueError("boom")

@on_event(bad)
def run(ctx, ev):
    F.CALLS.append(("tag", ev.id))
'''


def test_failing_predicate_disables_the_instance(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "pred.py", PRED)
    start(runner, [spec(proj, path, watch={"t0": T0 - 10, "t1": None})], enable=["A"])
    runner.feed_readings([(KEY, T0 + i, 5.0, True) for i in range(5)])
    assert runner.wait_idle()
    st = runner.state("A")
    assert not st.enabled and st.status == Status.DISABLED
    assert "boom" in st.disabled_reason and "boom" in st.status_text
    assert runlog(proj)["enabled"]["A"] is False


EDGE = '''\
ID = "edge"
SINKS = {"pressure": {"unit": "mbar"}}
from ferrodac.procedures import on_event
import procedures_fakes as F

@on_event(lambda view, ev: getattr(ev, "value", 99) < view.params["lim"])
def run(ctx, ev):
    F.CALLS.append(("tag", ev.id, ev.t))
'''


def test_predicate_edges_live_equal_build_report(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "edge.py", EDGE)
    vals = [5, 0.5, 0.4, 5, 0.3, 5]
    svc.add(KEY, [T0 + i for i in range(6)], vals, "mbar")
    s = spec(proj, path, params={"lim": 1.0}, watch={"t0": T0 - 10, "t1": None})
    start(runner, [s], enable=["A"])
    runner.feed_readings([(KEY, T0 + i, v, True) for i, v in enumerate(vals)])
    assert runner.wait_idle()
    live = [c[2] for c in calls()]
    assert live == [T0 + 1, T0 + 4]
    svc.clock.set(T0 + 1000)
    out = runner.build_report((T0 - 10, T0 + 100), timeout=10)
    assert [o.status for o in out] == ["skipped", "skipped"]          # same ids: deduped



def test_predicate_rearm_inside_a_true_region_does_not_refire(rig):
    """Fire once, re-arm (enable off/on) while the condition still holds, feed
    another true reading: no second run. A Build report window that starts inside
    the true region finds no event either, like live."""
    proj, svc, runner, _path = rig
    path = write_proc(proj, "edge.py", EDGE)
    s = spec(proj, path, params={"lim": 1.0}, watch={"t0": T0 - 10, "t1": None})
    start(runner, [s], enable=["A"])
    runner.feed_readings([(KEY, T0 + i, v, True) for i, v in enumerate([5, 0.5, 0.4])])
    assert runner.wait_idle()
    assert [c[2] for c in calls()] == [T0 + 1]
    runner.set_enabled("A", False)
    runner.set_enabled("A", True)
    runner.feed_readings([(KEY, T0 + 3, 0.3, True), (KEY, T0 + 4, 0.2, True)])
    assert runner.wait_idle()
    assert len(calls()) == 1
    svc.add(KEY, [T0 + i for i in range(5)], [5, 0.5, 0.4, 0.3, 0.2], "mbar")
    svc.clock.set(T0 + 1000)
    out = runner.build_report((T0 + 2, T0 + 100), timeout=10)        # starts inside
    assert out == [] and len(calls()) == 1


THR = '''\
ID = "thr"
SINKS = {"pressure": {"unit": "mbar"}}
from ferrodac.procedures import on_threshold
import procedures_fakes as F

@on_threshold("pressure", below=1.0, hold_s=2)
def run(ctx, ev):
    F.CALLS.append(("tag", ev.id, ev.t_cross, ev.value))
'''


def test_threshold_live_with_unit_conversion_and_window(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "thr.py", THR)
    svc.units[KEY] = "Pa"                                            # 100 Pa == 1 mbar
    start(runner, [spec(proj, path, watch={"t0": T0 + 10, "t1": None})], enable=["A"])
    pa = [500, 500, 90, 80, 70, 500, 500, 50, 40, 30, 20]
    runner.feed_readings([(KEY, T0 + i * 4, v, True) for i, v in enumerate(pa)])
    assert runner.wait_idle()
    # the first crossing (t=T0+8) lies before the window start: not fired
    assert calls() == [("tag", f"thr:pressure:below1:h2:{round((T0 + 28) * 1000)}",
                        T0 + 28, 0.5)]
    st = runner.state("A")
    assert st.status in (Status.OK, Status.ARMED)


TIMEOUT = '''\
ID = "pd"
HEADING = "Pumpdown"
SINKS = {"pressure": {"unit": "mbar"}}
PARAMS = {"threshold": 1e-3, "timeout_s": 60}
from ferrodac.procedures import on_tag

@on_tag(kind="pd")
def run(ctx, tag):
    t, v = ctx.wait_until("pressure", lambda p: p < ctx.params["threshold"],
                          timeout=ctx.params["timeout_s"])
    ctx.report(text="reached {{ v }}", v=v)
'''


def test_timeout_is_a_warning_result_with_ok_false_report(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "pd.py", TIMEOUT)
    with open(os.path.join(proj, "procedures", "pd.md"), "w", encoding="utf-8") as fh:
        fh.write("{% if ok %}reached{% else %}not reached within "
                 "{{ timeout_s | duration }}{% endif %}\n")
    contract.trust(path)                                             # the template is in it
    svc.add(KEY, [T0 + i for i in range(200)], [5.0] * 200, "mbar")
    svc.clock.set(T0 + 5000)
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("p1", T0, "pd"))
    st = runner.state("A")
    assert st.status == Status.WARNING and st.last_result["status"] == "done"
    res = svc.results()
    assert len(res) == 1 and res[0].severity == "warn" and res[0].t == T0 + 60
    assert "not reached within 1 min 00 s" in res[0].label
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    assert "not reached within 1 min 00 s" in doc


def test_a_report_not_placed_is_a_warning_with_the_reason(rig):
    """The doc service could not place the block: the run is not a plain 'ok' — a
    warning whose problems say where the report was meant to go."""
    proj, svc, runner, path = rig
    svc.not_placed = True
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("n1", T0, "probe"))
    st = runner.state("A")
    assert st.status == Status.WARNING and st.last_result["result"] == "warning"
    assert any("report not placed in README.md under 'Probes'" in p
               for p in st.last_result["problems"])
    rec = [r for r in runlog(proj)["runs"].values() if r["event"]["id"] == "n1"][0]
    assert rec["result"] == "warning" and rec["outputs"]["problems"]
    svc.not_placed = False
    with open(os.path.join(proj, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# Notes\n\n```\ntyping\n")                       # an open fence
    feed(runner, make_tag("n2", T0 + 1, "probe"))
    st = runner.state("A")
    assert st.last_result["result"] == "warning"
    assert any("unclosed code fence" in p for p in st.last_result["problems"])


BROKEN = '''\
ID = "broken"
from ferrodac.procedures import on_tag
import procedures_fakes as F

@on_tag(kind="broken")
def run(ctx, tag):
    F.CALLS.append(("tag", tag.id))
    if tag.label == "fail":
        raise KeyError("missing thing")
'''


def test_code_errors_leave_one_error_tag_per_kind_until_success(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "broken.py", BROKEN)
    start(runner, [spec(proj, path, bindings={})], enable=["A"])
    feed(runner, make_tag("b1", T0, "broken", label="fail"))
    feed(runner, make_tag("b2", T0 + 1, "broken", label="fail"))
    st = runner.state("A")
    assert st.status == Status.ERROR and "KeyError" in st.error and "broken.py" in st.error
    errs = svc.results("procedure-error")
    assert len(errs) == 1 and errs[0].severity == "error" and errs[0].local
    feed(runner, make_tag("b3", T0 + 2, "broken", label="ok"))
    assert runner.state("A").status == Status.OK
    feed(runner, make_tag("b4", T0 + 3, "broken", label="fail"))
    assert len(svc.results("procedure-error")) == 2                 # a fresh one after success


def test_untrusted_file_does_not_run_until_trusted(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "other.py", PROBE.replace('ID = "probe"', 'ID = "other"'),
                      trust=False)
    start(runner, [spec(proj, path)], enable=["A"])
    assert runner.state("A").status == Status.UNTRUSTED
    feed(runner, make_tag("u1", T0, "probe"))
    assert calls() == [] and runner.state("A").last_result["result"] == "error"
    contract.trust(path)
    runner.set_enabled("A", True)
    assert runner.wait_idle()
    assert runner.state("A").status != Status.UNTRUSTED
    rid = runner.rerun("A", "u1")
    assert runner.wait_run(rid, timeout=5)[0].status == "done"


def test_an_edited_template_needs_trust_again(rig):
    """Only the .md changed (a git pull): the next run refuses until it is trusted
    again — the template never renders untrusted."""
    proj, svc, runner, _path = rig
    path = write_proc(proj, "pd.py", TIMEOUT, trust=False)
    md = os.path.join(proj, "procedures", "pd.md")
    with open(md, "w", encoding="utf-8") as fh:
        fh.write("not reached\n")
    contract.trust(path)
    svc.add(KEY, [T0 + i for i in range(200)], [5.0] * 200, "mbar")
    svc.clock.set(T0 + 5000)
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("p1", T0, "pd"))
    assert runner.state("A").last_result["result"] == "warning"
    with open(md, "w", encoding="utf-8") as fh:
        fh.write("{{ cycler.__init__.__globals__ }}\n")
    feed(runner, make_tag("p2", T0 + 1, "pd"))
    st = runner.state("A")
    assert st.last_result["result"] == "error" and "not trusted" in st.error


def test_edited_file_reloads_before_its_next_run(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("e1", T0, "probe"))
    write_proc(proj, "probe.py", PROBE.replace('"probe result"', '"edited result"'))
    feed(runner, make_tag("e2", T0 + 1, "probe"))
    labels = sorted(m.label for m in svc.results())
    assert labels == ["edited result", "probe result"]


def test_build_report_replays_the_window(rig):
    proj, svc, runner, path = rig
    thr = write_proc(proj, "thr.py", THR)
    # pressure: crosses below 1 at T0+20 (held), back up, below again at T0+100
    ts = np.arange(0, 160, 5.0) + T0
    vs = np.where(((ts - T0) >= 20) & ((ts - T0) < 60) | ((ts - T0) >= 100), 0.5, 5.0)
    svc.add(KEY, ts, vs, "mbar")
    svc.put_tag(make_tag("w1", T0 + 30, "probe"))
    svc.put_tag(make_tag("w2", T0 + 5000, "probe"))                  # outside the span
    svc.put_tag(make_tag("w3", T0 + 40, "probe", refs=["procedure:Z"]))   # aimed elsewhere
    svc.clock.set(T0 + 10_000)
    start(runner, [spec(proj, path, "A"), spec(proj, thr, "B"), spec(proj, path, "C")],
          enable=["A", "B"])                                         # C stays disabled
    out = runner.build_report((T0, T0 + 200), timeout=10)
    by = {}
    for o in out:
        by.setdefault(o.instance_id, []).append(o)
    assert [o.event_id for o in by["A"]] == ["w1", f"span:{round(T0 * 1000)}-"
                                                   f"{round((T0 + 200) * 1000)}"]
    assert [o.event_id for o in by["B"]] == [
        f"thr:pressure:below1:h2:{round((T0 + 20) * 1000)}",
        f"thr:pressure:below1:h2:{round((T0 + 100) * 1000)}"]
    assert "C" not in by
    assert by["A"][0].block == docsection.HEADING_CREATED
    assert calls("span") == [("span", "A", T0, T0 + 200)]
    # hand-edit the block, rebuild: listed as skipped (already run), nothing rewritten
    readme = os.path.join(proj, "README.md")
    text = open(readme, encoding="utf-8").read()
    open(readme, "w", encoding="utf-8").write(text.replace("probe w1", "probe w1 (ok!)"))
    out2 = runner.build_report((T0, T0 + 200), timeout=10)
    assert {o.status for o in out2 if o.event_id == "w1"} == {"skipped"}
    # a forced window run re-runs and finds the hand edit
    rid = runner.run_now("A", span=(T0, T0 + 200))
    res = runner.wait_run(rid, timeout=10)
    assert res[0].block == docsection.KEPT_EDITED
    assert runner.wait_idle()
    st = runner.state("A")
    assert st.edited_blocks == ["A:w1"]
    rid = runner.resolve_edited("A", "A:w1", True)
    assert rid and runner.wait_run(rid, timeout=5)[0].block == docsection.REPLACED
    assert "(ok!)" not in open(readme, encoding="utf-8").read()


CTXTAGS = '''\
ID = "lens"
from ferrodac.procedures import on_tag
import procedures_fakes as F

@on_tag(kind="probe")
def run(ctx, ev):
    F.CALLS.append(("tag", ev.id, sorted(m.id for m in ctx.tags("probe"))))
'''


def test_other_projects_tags_never_fire_or_show(rig):
    """A parallel chamber's tag filed under another project, inside an overlapping
    span, neither fires (live, Build report) nor shows in ctx.tags; unfiled tags,
    tags filed here and tags aimed at the instance do."""
    proj, svc, runner, _path = rig
    path = write_proc(proj, "lens.py", CTXTAGS)
    tags = [make_tag("mine", T0 + 1, "probe", projects=["proj1"]),
            make_tag("free", T0 + 2, "probe"),
            make_tag("theirs", T0 + 3, "probe", projects=["projB"]),
            make_tag("ref-theirs", T0 + 4, "probe", refs=["project:projB"]),
            make_tag("aimed", T0 + 5, "probe", projects=["projB"], refs=["procedure:A"])]
    start(runner, [spec(proj, path, bindings={})], enable=["A"])
    for m in tags:
        feed(runner, m)
    assert [c[1] for c in calls()] == ["mine", "free", "aimed"]
    assert calls()[-1][2] == ["aimed", "free", "mine"]               # ctx.tags: this lens
    F.CALLS.clear()
    for m in tags:
        svc.put_tag(m)
    svc.clock.set(T0 + 1000)
    # a second instance that never saw them live: Build report finds the same set
    # (the aimed tag is A's, so B gets only the two that belong to this project)
    start(runner, [spec(proj, path, bindings={}), spec(proj, path, "B", bindings={})],
          enable=["B"])
    out = runner.build_report((T0, T0 + 100), timeout=10)
    assert sorted(o.event_id for o in out if o.instance_id == "A") == ["aimed", "free",
                                                                       "mine"]
    assert sorted(o.event_id for o in out if o.instance_id == "B" and o.status == "done") \
        == ["free", "mine"]
    assert sorted(c[1] for c in calls()) == ["free", "mine"]


TWO_THR = '''\
ID = "two"
SINKS = {"pressure": {"unit": "mbar"}}
from ferrodac.procedures import on_threshold
import procedures_fakes as F

@on_threshold("pressure", below=1e-2)
def rough(ctx, ev):
    F.CALLS.append(("rough", ev.id))
    ctx.report(text="rough {{ event.id }}")

@on_threshold("pressure", below=1e-3)
def high(ctx, ev):
    F.CALLS.append(("high", ev.id))
    ctx.report(text="high {{ event.id }}")
'''


def test_two_thresholds_on_one_sink_run_their_own_handler(rig):
    """One sample crossing both levels runs both handlers, each with its own event
    (two blocks); Run again on a crossing only one level saw runs only that one."""
    proj, svc, runner, _path = rig
    path = write_proc(proj, "two.py", TWO_THR)
    start(runner, [spec(proj, path, watch={"t0": T0 - 10, "t1": None})], enable=["A"])
    runner.feed_readings([(KEY, T0, 1.0, True), (KEY, T0 + 1, 1e-4, True)])
    assert runner.wait_idle()
    assert sorted(c[0] for c in F.CALLS) == ["high", "rough"]
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    assert doc.count("ferrodac:block id=") == 2
    # back up, then a crossing only the rough level sees
    runner.feed_readings([(KEY, T0 + 2, 1.0, True), (KEY, T0 + 3, 5e-3, True)])
    assert runner.wait_idle()
    rough_only = [c[1] for c in F.CALLS if c[0] == "rough"][-1]
    assert len(F.CALLS) == 3
    rid = runner.rerun("A", rough_only)
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert [c[0] for c in F.CALLS[3:]] == ["rough"]


KEYED = '''\
ID = "keyed"
SINKS = {"pressure": {"unit": "mbar"}}
from ferrodac.procedures import on_event
import procedures_fakes as F

@on_event(lambda view, ev: "batch-42" if getattr(ev, "value", 99) < 1 else None)
def run(ctx, ev):
    F.CALLS.append(("tag", ev.id, ev.t))
    ctx.report(text="batch at {{ event.t }}")
'''


def test_keyed_predicate_does_not_rerun_after_a_rearm(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "keyed.py", KEYED)
    start(runner, [spec(proj, path, watch={"t0": T0 - 10, "t1": None})], enable=["A"])
    runner.feed_readings([(KEY, T0 + i, v, True) for i, v in enumerate([5, 0.5, 0.4])])
    assert runner.wait_idle()
    assert [c[1:] for c in calls()] == [("evt:run:batch-42", T0 + 1)]
    doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
    runner.set_enabled("A", False)                                   # a re-arm
    runner.set_enabled("A", True)
    runner.feed_readings([(KEY, T0 + 10 + i, v, True) for i, v in enumerate([5, 0.3])])
    assert runner.wait_idle()
    assert len(calls()) == 1                                         # deduped on the key
    assert open(os.path.join(proj, "README.md"), encoding="utf-8").read() == doc


def test_disable_drops_the_queue_without_losing_it(rig):
    """Disable with a running job, a queued trigger, a queued manual run and a queued
    Build report scan: every waiter returns at once with 'cancelled', the trigger
    and the manual run are offered as skipped, and Run again on the manual run
    still creates its trigger tag."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("d1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.feed_tag(make_tag("d2", T0 + 1, "probe"), True)
    manual = runner.run_now("A", t=T0 + 2)
    scan = runner.run_now("A", span=(T0 - 10, T0 + 10))
    result: dict = {}

    def report():
        result["out"] = runner.build_report((T0 - 10, T0 + 100), timeout=30)
    th = threading.Thread(target=report)
    th.start()
    th.join(5)
    assert not th.is_alive()
    assert [o.status for o in result["out"]] == ["busy"]             # never queued behind
    assert runner.state("A").queued == 3                             # d2, manual, scan
    runner.set_enabled("A", False)
    assert [o.status for o in runner.wait_run(manual, timeout=1)] == ["cancelled"]
    assert [o.status for o in runner.wait_run(scan, timeout=1)] == ["cancelled"]
    assert runner.wait_idle()
    st = runner.state("A")
    assert st.skipped == 2 and st.queued == 0
    F.GATES["A"].set()
    runner.set_enabled("A", True)
    assert runner.wait_idle()
    manual_id = [e["id"] for e in st.skipped_events if e["id"] not in ("d1", "d2")][0]
    rid = runner.rerun("A", manual_id)
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert manual_id in svc.tags and svc.tags[manual_id].refs == ["procedure:A"]


def test_build_report_has_one_deadline_and_cleans_up(rig):
    """Behind a running window scan, Build report gives up at its deadline, lists
    'timeout' and takes its own queued scan out (no stray run later)."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    svc.put_tag(make_tag("s1", T0, "probe"))
    F.GATES["A"] = threading.Event()
    rid = runner.run_now("A", span=(T0 - 10, T0 + 10))               # a scan that blocks
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    import time as _time
    t = _time.monotonic()
    out = runner.build_report((T0 - 10, T0 + 10), timeout=0.5)
    assert _time.monotonic() - t < 3
    assert [o.status for o in out] == ["timeout"]
    assert runner.wait_idle(timeout=0.5) is False                    # the scan still runs …
    assert wait_for(lambda: runner.state("A").queued == 0)           # … but nothing queued
    flag = threading.Event()
    flag.set()
    out = runner.build_report((T0 - 10, T0 + 10), timeout=30, cancelled=flag.is_set)
    assert [o.status for o in out] == ["cancelled"]
    F.GATES["A"].set()
    assert runner.wait_run(rid, timeout=5)[0].status == "done"
    assert runner.wait_idle()


def test_shutdown_releases_queued_waiters(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("w1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    rid = runner.run_now("A", t=T0 + 1)
    runner.shutdown(timeout=1.0)
    assert [o.status for o in runner.wait_run(rid, timeout=1)] == ["cancelled"]
    runs = runlog(proj)["runs"]
    kept = [r for r in runs.values() if r.get("create_tag")]
    assert len(kept) == 1 and kept[0]["status"] == "interrupted"     # the manual tag survives


def _procedure_threads(pid):
    return [th for th in threading.enumerate()
            if th.name == f"procedure-{pid[:8]}" and th.is_alive()]


def test_project_switch_keeps_a_running_run_reachable(rig):
    """Switch away and back (or Update from library) mid-run: the run continues,
    a new firing queues behind it instead of starting a second thread, and remove
    still cancels it (recorded interrupted)."""
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("r1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.set_instances([])                                         # switched away
    runner.set_instances([spec(proj, path)])                         # and back
    runner.feed_tag(make_tag("r2", T0 + 1, "probe"), True)
    # the state is gone between the two posts above (seen on Windows CI): poll
    # None-safely until the re-armed instance reports the queued firing
    assert wait_for(lambda: (st := runner.state("A")) is not None and st.queued == 1)
    assert runner.state("A").status == Status.RUNNING
    assert len(_procedure_threads("A")) == 1
    runner.remove("A")
    assert wait_for(lambda: not _procedure_threads("A"), timeout=3)
    runs = runlog(proj)["runs"]
    assert {r["event"]["id"]: r["status"] for r in runs.values()}["r1"] == "interrupted"


def test_shutdown_cancels_a_run_whose_project_was_switched_away(rig):
    proj, svc, runner, path = rig
    start(runner, [spec(proj, path)], enable=["A"])
    F.GATES["A"] = threading.Event()
    runner.feed_tag(make_tag("x1", T0, "probe"), True)
    assert wait_for(lambda: runner.state("A").status == Status.RUNNING)
    runner.set_instances([])
    assert runner.wait_idle(timeout=0.3) is False                    # still running
    runner.shutdown(timeout=2.0)
    assert not _procedure_threads("A")
    assert [r["status"] for r in runlog(proj)["runs"].values()] == ["interrupted"]


def _local(proj):
    return os.path.join(proj, "procedures", "local.json")


def _write_local(proj, text):
    os.makedirs(os.path.join(proj, "procedures"), exist_ok=True)
    with open(_local(proj), "w", encoding="utf-8") as fh:
        fh.write(text)


def test_runlog_never_overwrites_a_file_it_could_not_set_aside(tmp_path, monkeypatch):
    """Unreadable and the aside fails too (a Windows sharing violation): nothing is
    written over it this session, so the enable switches and history survive."""
    proj = str(tmp_path / "p")
    _write_local(proj, '{"enabled": {"A": true}, "runs": {')            # torn / locked
    import ferrodac.procedures.runner as R

    def refuse(*_a, **_k):
        raise PermissionError("in use")
    monkeypatch.setattr(R.os, "replace", refuse)
    rl = RunLog(proj)
    assert rl.save_blocked
    rl.set_enabled("B", True, T0)
    rl.start("B|e|1|", {"instance": "B", "status": "started", "started": T0,
                        "event": {"id": "e"}})
    monkeypatch.undo()
    assert open(_local(proj), encoding="utf-8").read() == '{"enabled": {"A": true}, "runs": {'


def test_runlog_sets_wrong_shapes_aside_before_replacing_them(tmp_path):
    proj = str(tmp_path / "p")
    folder = os.path.join(proj, "procedures")
    _write_local(proj, '["not", "an", "object"]')
    rl = RunLog(proj)
    rl.set_enabled("A", True, T0)
    asides = [n for n in os.listdir(folder) if n.startswith("local.json.corrupt-")]
    assert len(asides) == 1
    _write_local(proj, "{broken")                                     # same second again
    RunLog(proj).set_enabled("A", True, T0)
    asides = [n for n in os.listdir(folder) if n.startswith("local.json.corrupt-")]
    assert len(asides) == 2                                          # never overwritten
    _write_local(proj, json.dumps({"enabled": {"A": True}, "runs": ["odd"]}))
    rl = RunLog(proj)
    assert rl.enabled("A")                                           # the good part kept
    rl.set_enabled("B", True, T0)
    partial = [n for n in os.listdir(folder) if n.startswith("local.json.partial-")]
    assert len(partial) == 1
    assert json.load(open(os.path.join(folder, partial[0]), encoding="utf-8"))["runs"] \
        == ["odd"]


REACH = '''\
ID = "reach"
SINKS = {"pressure": {"unit": "mbar"}}
PARAMS = {"timeout_s": 60}
from ferrodac.procedures import on_tag

@on_tag(kind="reach")
def run(ctx, tag):
    t, v = ctx.wait_until("pressure", lambda p: p < 1, timeout=ctx.params["timeout_s"])
    ctx.tag(t, f"reached after {t - tag.t:.0f} s")
'''


def test_a_timeout_result_and_a_later_success_share_one_tag(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "reach.py", REACH)
    svc.add(KEY, [T0 + i for i in range(200)], [5.0] * 200, "mbar")
    svc.clock.set(T0 + 5000)
    start(runner, [spec(proj, path)], enable=["A"])
    feed(runner, make_tag("r1", T0, "reach"))
    res = svc.results()
    assert len(res) == 1 and res[0].severity == "warn"
    svc.add(KEY, [T0 + i for i in range(200)], [5.0] * 30 + [0.5] * 170, "mbar")
    rid = runner.rerun("A", "r1")
    assert runner.wait_run(rid, timeout=5)[0].result == "ok"
    res = svc.results()
    assert len(res) == 1 and res[0].severity == "info" and res[0].label == "reached after 30 s"
    svc.add(KEY, [T0 + i for i in range(200)], [5.0] * 200, "mbar")   # and back
    rid = runner.rerun("A", "r1")
    runner.wait_run(rid, timeout=5)
    res = svc.results()
    assert len(res) == 1 and res[0].severity == "warn"


def test_live_units_are_asked_again(rig):
    """The unit is unknown when the first reading arrives (ports not refreshed):
    not cached, so the next reading converts; a unit that changes is picked up
    after refresh_units (what the app calls when its ports change)."""
    proj, svc, runner, _path = rig
    path = write_proc(proj, "thr.py", THR.replace("hold_s=2", "hold_s=0"))
    start(runner, [spec(proj, path, watch={"t0": T0 - 10, "t1": None})], enable=["A"])
    runner.feed_readings([(KEY, T0, 500.0, True)])                   # unit "" here
    assert runner.wait_idle()
    svc.units[KEY] = "Pa"                                            # now known
    runner.feed_readings([(KEY, T0 + 1, 500.0, True), (KEY, T0 + 2, 50.0, True)])
    assert runner.wait_idle()
    assert [c[3] for c in calls()] == [0.5]                          # 50 Pa = 0.5 mbar
    svc.units[KEY] = "mbar"                                          # the source changed
    runner.refresh_units()
    runner.feed_readings([(KEY, T0 + 3, 5.0, True), (KEY, T0 + 4, 0.7, True)])
    assert runner.wait_idle()
    assert [c[3] for c in calls()] == [0.5, 0.7]


def test_build_report_lists_a_hub_gap_in_the_replayed_history(rig):
    proj, svc, runner, _path = rig
    path = write_proc(proj, "thr.py", THR)
    svc.add(KEY, [T0 + i for i in range(10)], [5.0] * 10, "mbar")
    svc.problems[KEY] = "hub unreachable for 12:00-13:00"
    svc.clock.set(T0 + 1000)
    start(runner, [spec(proj, path)], enable=["A"])
    out = runner.build_report((T0, T0 + 100), timeout=10)
    assert [(o.status, o.result) for o in out] == [("incomplete", "warning")]
    assert out[0].problems == ["hub unreachable for 12:00-13:00"]
    assert runner.wait_idle()
    assert runner.state("A").last_result["problems"] == ["hub unreachable for 12:00-13:00"]
