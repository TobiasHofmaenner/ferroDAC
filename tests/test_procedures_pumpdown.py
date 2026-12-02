"""The built-in pump-down procedure end to end on synthetic data (DESIGN §18.4 "The
kind"): copied from the library into a project, routed to a Pa gauge, triggered by
the operator's tag while the data is still arriving, it writes its block under
"Pumpdown" of the project README with a doc-relative chart link and files a
result tag; a pump-down that never reaches the threshold is reported as such."""

from __future__ import annotations

import os
import threading

import numpy as np
import pytest
from procedures_fakes import T0, FakeServices, make_tag, wait_for

from ferrodac.procedures import InstanceSpec, ProcedureRunner, Status, docsection, loader

KEY = "gauge-uuid/p1"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))


def setup_project(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "README.md").write_text("# Glovebox GB-7\n\n## 2 Pumpdown\n\nPumps: 2x scroll.\n\n"
                                    "## 3 Leak rate\n\nTBD.\n")
    info = loader.find_template("pumpdown", str(proj))
    assert info is not None and info.source == "builtin"
    path = loader.copy_into_project(info, str(proj))
    assert os.path.isfile(proj / "procedures" / "pumpdown.md")
    return str(proj), path


def curve(svc, tau=300.0, floor=1e-4, n=6000, step=1.0):
    ts = T0 + np.arange(n) * step
    mbar = 1013.0 * np.exp(-(ts - T0) / tau) + floor
    svc.add(KEY, ts, mbar * 100.0, "Pa")                     # the gauge reports Pa
    return ts, mbar


def test_pumpdown_end_to_end_live(tmp_path):
    proj, path = setup_project(tmp_path)
    svc = FakeServices()
    ts, mbar = curve(svc)
    from ferrodac.procedures import contract
    contract.trust(path)                                       # the project copy
    runner = ProcedureRunner(svc, clock=svc.clock)
    try:
        spec = InstanceSpec(id="a1b2", name="Chamber A", template_path=path,
                            template_id="pumpdown", bindings={"pressure": KEY},
                            project_id="proj1", project_path=proj,
                            project_span=(T0 - 3600, None), project_name="GB-7")
        runner.set_instances([spec])
        runner.set_enabled("a1b2", True)
        assert runner.wait_idle()
        svc.clock.set(T0 + 2)
        runner.feed_tag(make_tag("op-tag", T0, "pumpdown", label="pumps on"), True)
        assert wait_for(lambda: runner.state("a1b2").status == Status.RUNNING)
        assert wait_for(lambda: "waiting for p < 0.001 mbar" in
                        runner.state("a1b2").status_text)

        def advance():
            while runner.state("a1b2").status == Status.RUNNING:
                svc.clock.advance(20.0)
                threading.Event().wait(0.002)
        mover = threading.Thread(target=advance)
        mover.start()
        assert runner.wait_idle(timeout=20)
        mover.join(5)
        st = runner.state("a1b2")
        assert st.status == Status.OK, st.error
        i = int(np.argmax(mbar < 1e-3))
        res = svc.results()
        assert len(res) == 1
        r = res[0]
        assert r.t == ts[i] and r.label == f"Chamber A: pump-down {(ts[i] - T0) / 60:.1f} min"
        assert float(r.payload["dt_s"]) == pytest.approx(ts[i] - T0, abs=0.1)
        assert r.refs == ["procedure:a1b2"] and r.projects == ["proj1"]
        doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
        block = docsection.find_block(doc, "a1b2:op-tag")
        assert block is not None and not block.edited
        assert doc.index("Pumps: 2x scroll.") < doc.index("ferrodac:block") \
            < doc.index("## 3 Leak rate")
        assert "**Chamber A**" in block.body and "1.01e3 mbar" in block.body
        assert "](reports/procedures/a1b2/op-tag/plot.png)" in block.body
        job = svc.plots[-1]
        assert job.keys == (KEY,) and job.log_y and job.hlines == (1e-3,)
        assert job.marks == (T0, ts[i]) and os.path.isfile(job.dest_path)
        assert svc.commits == [(proj, "procedure Chamber A: op-tag")]
    finally:
        runner.shutdown()


def test_pumpdown_not_reached(tmp_path):
    proj, path = setup_project(tmp_path)
    svc = FakeServices()
    curve(svc, floor=5e-3, n=12_000, step=1.0)                 # stalls above 1e-3 mbar
    from ferrodac.procedures import contract
    contract.trust(path)
    svc.clock.set(T0 + 20_000)                                 # placed afterwards
    runner = ProcedureRunner(svc, clock=svc.clock)
    try:
        spec = InstanceSpec(id="a1b2", name="Chamber A", template_path=path,
                            params={"timeout_s": 3600}, bindings={"pressure": KEY},
                            project_id="proj1", project_path=proj)
        runner.set_instances([spec])
        assert runner.wait_idle()
        rid = runner.run_now("a1b2", t=T0)                     # the chart menu, disabled
        out = runner.wait_run(rid, timeout=10)
        assert out is not None and out[0].status == "done" and out[0].result == "warning"
        res = svc.results()
        assert len(res) == 1 and res[0].severity == "warn" and res[0].t == T0 + 3600
        doc = open(os.path.join(proj, "README.md"), encoding="utf-8").read()
        assert "did **not** fall\nbelow 1.00e-3 mbar within 1 h 00 min." in doc
    finally:
        runner.shutdown()
