"""The ctx API (DESIGN §18.4 "Runs", "The ctx API"): the data-time polling cursor of
wait_until (deadline, window cap, timeout, cancel, equal timestamps), value_at,
unit conversion, deterministic result-tag ids and refs, report blocks and the
run's asset folder."""

from __future__ import annotations

import os
import threading
import uuid

import numpy as np
import pytest
from procedures_fakes import T0, FakeServices, make_tag, wait_for

from ferrodac.procedures import docsection
from ferrodac.procedures.context import (NAMESPACE, Context, InstanceRef, ProjectRef,
                                         SinkHandle)
from ferrodac.procedures.contract import Cancelled, ProcedureError, Timeout
from ferrodac.procedures.events import TagEvent, ThresholdEvent

KEY = "dev1/p"


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))


def make_ctx(tmp_path, svc, event=None, *, unit="mbar", src_unit="mbar", window_end=None,
             cancel=None, doc="README.md", tags=None):
    event = event or TagEvent(make_tag("trig", T0, "pumpdown", refs=["sample:S1"]))
    sinks = {"pressure": SinkHandle("pressure", KEY, unit, "Chamber pressure", True,
                                    src_unit),
             "spare": SinkHandle("spare", "", "", "Spare", False)}
    tag_source = None
    if tags is not None:
        def tag_source(kind, t0, t1):
            return [m for m in tags if kind is None or m.kind == kind]
    return Context(svc, instance=InstanceRef("inst1", "Chamber A", "pumpdown"),
                   project=ProjectRef("proj1", "Proj", str(tmp_path / "proj"), (T0, None)),
                   event=event, params={"threshold": 1e-3}, sinks=sinks,
                   template_path=str(tmp_path / "proj" / "procedures" / "pumpdown.py"),
                   heading="Pumpdown", doc=doc, cancel=cancel or threading.Event(),
                   window_end=window_end, tag_source=tag_source)


def decay(svc, n=600, step=1.0, unit="mbar", scale=1.0):
    ts = T0 + np.arange(n) * step
    vs = 1000.0 * np.exp(-(ts - T0) / 30.0) * scale
    svc.add(KEY, ts, vs, unit)
    return ts, vs


def test_wait_until_replay_finds_first_sample(tmp_path):
    svc = FakeServices()
    ts, vs = decay(svc)
    svc.clock.set(T0 + 10_000)                         # long after: a re-run
    ctx = make_ctx(tmp_path, svc)
    t, v = ctx.wait_until("pressure", lambda p: p < 1.0, timeout=3600)
    i = int(np.argmax(vs < 1.0))
    assert (t, v) == (ts[i], vs[i])


def test_wait_until_live_polls_until_data_arrives(tmp_path):
    svc = FakeServices()
    ts, vs = decay(svc)
    svc.clock.set(T0 + 5)
    ctx = make_ctx(tmp_path, svc)
    box = {}
    th = threading.Thread(target=lambda: box.setdefault(
        "r", ctx.wait_until("pressure", lambda p: p < 1.0, timeout=3600, poll_s=0.005)))
    th.start()
    for _ in range(300):
        svc.clock.advance(1.0)
        if not th.is_alive():
            break
        threading.Event().wait(0.002)
    th.join(5)
    i = int(np.argmax(vs < 1.0))
    assert box["r"] == (ts[i], vs[i])


def test_wait_until_timeout_in_closed_window_and_live(tmp_path):
    svc = FakeServices()
    decay(svc, n=100)                                      # never below 1e-9
    svc.clock.set(T0 + 10_000)
    ctx = make_ctx(tmp_path, svc)
    with pytest.raises(Timeout) as ei:
        ctx.wait_until("pressure", lambda p: p < 1e-9, timeout=50)
    assert ei.value.deadline == T0 + 50 and ei.value.timeout == 50
    # coverage ends before the deadline, the present is past it: Timeout too
    with pytest.raises(Timeout):
        ctx.wait_until("pressure", lambda p: p < 1e-9, timeout=500)


def test_value_at_finds_the_first_stored_sample(tmp_path):
    """A trigger tag placed exactly on the first stored sample: value_at(t) must
    return that sample, not None (the coverage edge sits on it)."""
    svc = FakeServices()
    ts, vs = decay(svc, n=5)
    svc.clock.set(T0 + 100)
    ctx = make_ctx(tmp_path, svc)
    assert ctx.value_at("pressure", T0) == (ts[0], vs[0])
    assert ctx.value_at("pressure", T0 + 2.5) == (ts[2], vs[2])
    assert ctx.value_at("pressure", T0 - 1) is None


def test_wait_until_history_stops_at_the_deadline_without_walking_to_now(tmp_path):
    """A re-run of an old event whose condition never held must not read the whole
    store up to the present: the walk ends at the data-time deadline."""
    svc = FakeServices()
    decay(svc, n=10)                                       # a few samples at T0
    svc.clock.set(T0 + 400 * 86400)                        # the present: 400 days later
    reads = []
    inner = svc.read_raw
    svc.read_raw = lambda *a: (reads.append(a[1:3]) or inner(*a))
    ctx = make_ctx(tmp_path, svc)
    with pytest.raises(Timeout) as ei:
        ctx.wait_until("pressure", lambda p: p < 1e-9, timeout=50)
    assert ei.value.deadline == T0 + 50
    assert len(reads) <= 2, reads                          # not 9600 hourly chunks


def test_wait_until_deadline_capped_at_window_end(tmp_path):
    svc = FakeServices()
    decay(svc, n=300)
    svc.clock.set(T0 + 10_000)
    ctx = make_ctx(tmp_path, svc, window_end=T0 + 20)
    with pytest.raises(Timeout) as ei:
        ctx.wait_until("pressure", lambda p: p < 1.0, timeout=3600)   # needs ~207 s
    assert ei.value.deadline == T0 + 20
    # a window end before `after` does not cap (targeted run of an old tag)
    ctx2 = make_ctx(tmp_path, svc, window_end=T0 - 100)
    assert ctx2.wait_until("pressure", lambda p: p < 1.0, timeout=3600)[0] > T0 + 200


def test_wait_until_cancel(tmp_path):
    svc = FakeServices()
    decay(svc)
    svc.clock.set(T0 + 3)
    cancel = threading.Event()
    ctx = make_ctx(tmp_path, svc, cancel=cancel)
    box = {}

    def go():
        try:
            ctx.wait_until("pressure", lambda p: p < 1.0, poll_s=0.01)
        except Cancelled:
            box["cancelled"] = True
    th = threading.Thread(target=go)
    th.start()
    assert wait_for(lambda: len(svc.read_calls) >= 2)
    cancel.set()
    th.join(5)
    assert box == {"cancelled": True} and ctx.cancelled
    with pytest.raises(Cancelled):
        ctx.check()


class Trickle:
    """read_raw over a list the test appends to — samples sharing a timestamp can
    arrive in separate polls, which a clock-gated fake cannot express."""

    def __init__(self):
        self.samples: list = []
        self.lock = threading.Lock()
        self.reads = 0

    def now(self):
        return T0 + 100

    def read_raw(self, key, t0, t1, problems):
        with self.lock:
            self.reads += 1
            s = [(t, v) for t, v in self.samples if t0 <= t <= t1]
        return np.array([t for t, _ in s]), np.array([v for _, v in s])

    def coverage(self, key):
        return []


def test_wait_until_counts_equal_timestamps(tmp_path):
    svc = Trickle()
    svc.samples = [(T0, 0.5), (T0 + 10, 5.0)]          # a sample AT `after` counts
    ctx = make_ctx(tmp_path, svc)
    assert ctx.wait_until("pressure", lambda p: p < 1.0) == (T0, 0.5)
    seen = []
    svc.samples = [(T0 + 10, 5.0)]

    def pred(v):
        seen.append(v)
        return v < 1.0
    box = {}
    th = threading.Thread(target=lambda: box.setdefault(
        "r", ctx.wait_until("pressure", pred, after=T0 + 1, poll_s=0.005)))
    th.start()
    assert wait_for(lambda: svc.reads >= 3)
    with svc.lock:
        svc.samples.append((T0 + 10, 7.0))              # same timestamp, arrives later
    assert wait_for(lambda: seen == [5.0, 7.0])
    with svc.lock:
        svc.samples.append((T0 + 10, 0.25))
    th.join(5)
    assert box["r"] == (T0 + 10, 0.25)
    assert seen == [5.0, 7.0, 0.25]                       # none lost, none repeated


def test_value_at_and_units(tmp_path):
    svc = FakeServices()
    ts, vs = decay(svc, unit="Pa", scale=100.0)            # the gauge speaks Pa
    svc.clock.set(T0 + 10_000)
    ctx = make_ctx(tmp_path, svc, src_unit="Pa")           # the sink wants mbar
    t, v = ctx.read("pressure", T0, T0 + 5)
    assert np.allclose(v, vs[:6] / 100.0)
    assert ctx.value_at("pressure", T0 + 10.5) == pytest.approx((ts[10], vs[10] / 100.0))
    assert ctx.value_at("pressure", T0 - 1) is None
    assert ctx.value_at("pressure", T0 + 99_999)[0] == ts[-1]
    t, v = ctx.wait_until("pressure", lambda p: p < 1.0)    # mbar threshold
    assert v < 1.0 and v * 100 == pytest.approx(vs[int(np.argmax(vs / 100 < 1.0))])
    qt, qv = ctx.query("pressure", T0, T0 + 599, max_points=50)
    assert len(qt) <= 2 * 50 + 12 and qv.max() == pytest.approx(1000.0)
    bad = make_ctx(tmp_path, svc, src_unit="K")
    with pytest.raises(ProcedureError, match="convert"):
        bad.read("pressure", T0, T0 + 5)
    with pytest.raises(ProcedureError, match="not routed"):
        ctx.read("spare", T0, T0 + 5)
    with pytest.raises(ProcedureError, match="no sink"):
        ctx.read("nope", T0, T0 + 5)


def test_problems_are_collected(tmp_path):
    svc = FakeServices()
    decay(svc)
    svc.clock.set(T0 + 10_000)
    svc.problems[KEY] = "hub coverage unavailable"
    ctx = make_ctx(tmp_path, svc)
    ctx.read("pressure", T0, T0 + 5)
    ctx.read("pressure", T0, T0 + 5)
    assert ctx.problems == ["hub coverage unavailable"]


def test_result_tags_are_deterministic_with_refs(tmp_path):
    svc = FakeServices()
    ctx = make_ctx(tmp_path, svc)
    a = ctx.tag(T0 + 5, "first", payload={"dt_s": 1.5, "n": 3})
    b = ctx.tag(T0 + 6, "second", severity="warning")
    k = ctx.tag(T0 + 7, "keyed", key="dt")
    assert a == uuid.uuid5(NAMESPACE, "inst1:trig:0").hex
    m = svc.tags[a]
    assert m.kind == "result" and m.origin_kind == "procedure" and m.origin_id == "inst1"
    assert m.projects == ["proj1"] and m.payload == {"dt_s": "1.5", "n": "3"}
    assert m.refs == ["sample:S1", "procedure:inst1"]
    assert svc.tags[b].severity == "warn" and ctx.warned
    again = make_ctx(tmp_path, svc)                     # a re-run of the same event
    assert again.tag(T0 + 5, "first") == a and again.tag(T0 + 6, "x") == b
    assert again.tag(T0 + 9, "keyed later", key="dt") == k
    assert svc.tags[k].version == 2 and svc.tags[k].label == "keyed later"
    assert ctx.outputs["tags"] == [a, b, k]


def test_result_refs_leave_the_sample_to_the_apps_stamping(tmp_path):
    """Sample spans are per machine (DESIGN §18.2), and only the app knows which
    machine it is: a result without a trigger sample ref carries just the procedure
    ref and is stamped by MarkerModel.stamp_membership on the app side. The context
    never picks a covering span itself, so a peer's span cannot mis-file a result."""
    svc = FakeServices()
    samples = [make_tag("s-old", T0 - 500, "sample", t_end=T0 - 100, refs=["sample:OLD"]),
               make_tag("s-cur", T0 - 50, "sample", refs=["sample:CUR"])]
    ev = ThresholdEvent("pressure", KEY, T0, 0.5)
    ctx = make_ctx(tmp_path, svc, event=ev, tags=samples)
    assert ctx.result_refs() == ["procedure:inst1"]


def test_report_blocks_and_asset_paths(tmp_path):
    svc = FakeServices()
    proj = tmp_path / "proj"
    ctx = make_ctx(tmp_path, svc, doc="docs/report.md")
    assert ctx.run_dir == os.path.join(str(proj), "reports", "procedures", "inst1", "trig")
    png = ctx.save("raw.png", b"\x89PNG")
    assert png == "reports/procedures/inst1/trig/raw.png" and os.path.isfile(png.abs_path)
    text = ctx.report(text="dt {{ dt | duration }} ok={{ ok }} ![p]({{ img }}) "
                           "{{ instance.name }} {{ event.id }}", dt=750, img=png)
    assert text == ("dt 12 min 30 s ok=True ![p](../reports/procedures/inst1/trig/raw.png)"
                    " Chamber A trig")
    doc = (proj / "docs" / "report.md").read_text()
    assert "## Pumpdown" in doc and text in doc
    assert ctx.outputs["blocks"][-1]["action"] == docsection.HEADING_CREATED
    ctx.report(text="second {{ dt }}", dt=1)                  # same run: same block
    assert ctx.outputs["blocks"][-1]["action"] == docsection.REPLACED
    doc = (proj / "docs" / "report.md").read_text()
    (proj / "docs" / "report.md").write_text(doc.replace("second 1", "second 1 (checked)"))
    ctx.report(text="third")
    assert ctx.outputs["blocks"][-1]["action"] == docsection.KEPT_EDITED
    with pytest.raises(ProcedureError, match="inside the project"):
        ctx.report(text="x", doc="../outside.md")
    with pytest.raises(ProcedureError):
        ctx.save("../x.png", b"")


def test_report_uses_the_procedure_template(tmp_path):
    svc = FakeServices()
    tdir = tmp_path / "proj" / "procedures"
    tdir.mkdir(parents=True)
    (tdir / "pumpdown.md").write_text("project template {{ value | sci }}\n")
    ctx = make_ctx(tmp_path, svc)
    assert ctx.report(value=0.00123) == "project template 1.23e-3\n"
    # the same run's block is replaced where it stands, whatever heading is asked for
    assert ctx.report(template="pumpdown", value=1.0, heading="Other").startswith("project")
    doc = (tmp_path / "proj" / "README.md").read_text()
    assert "## Other" not in doc and "1.00e0" in doc and ctx.outputs["blocks"][-1]["action"] \
        == docsection.REPLACED


def test_plot_job_and_dimension_check(tmp_path):
    svc = FakeServices()
    ctx = make_ctx(tmp_path, svc)
    rel = ctx.plot(["pressure"], T0 - 60, T0 + 60, title="T", log_y=True, hlines=[1e-3],
                   marks=[T0])
    assert rel == "reports/procedures/inst1/trig/plot.png"
    job = svc.plots[-1]
    assert job.keys == (KEY,) and job.units == ("mbar",) and job.log_y is True
    assert job.names == ("Chamber A · Chamber pressure",) and job.hlines == (1e-3,)
    assert job.dest_path == rel.abs_path and job.cancel is not None
    ctx.plot(panel="Pressures", t0=T0, t1=T0 + 1, name="panel")
    assert svc.plots[-1].panel == "Pressures" and svc.plots[-1].keys == ()
    ctx._sinks["temp"] = SinkHandle("temp", "dev1/T", "K", "Temp", True, "K")
    with pytest.raises(ProcedureError, match="one dimension"):
        ctx.plot(["pressure", "temp"], T0, T0 + 1)


def test_plot_default_end_is_data_time_never_the_wall_clock(tmp_path):
    """A re-run months later draws the same window: t1 defaults to the event end,
    else where the run's wait ended, else the window end — never now()."""
    svc = FakeServices()
    decay(svc)
    svc.clock.set(T0 + 10_000_000)                     # months later
    ctx = make_ctx(tmp_path, svc)
    with pytest.raises(ProcedureError, match="needs t1"):
        ctx.plot(["pressure"])                         # point event, nothing else known
    t, _v = ctx.wait_until("pressure", lambda p: p < 1.0, timeout=3600)
    ctx.plot(["pressure"])
    assert (svc.plots[-1].t0, svc.plots[-1].t1) == (T0, t)
    ctx = make_ctx(tmp_path, svc, window_end=T0 + 500)
    ctx.plot(["pressure"])
    assert svc.plots[-1].t1 == T0 + 500
    region = TagEvent(make_tag("rec", T0, "recording", t_end=T0 + 120))
    ctx = make_ctx(tmp_path, svc, region, window_end=T0 + 500)
    ctx.plot(["pressure"])
    assert svc.plots[-1].t1 == T0 + 120
