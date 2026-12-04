"""The procedure.* verbs the 1.2.0 card actions got on the control surface (DESIGN
§18.4): configure (⚙), run_again, resolve_block, trust, import, library_diff /
update_from_library, wait, runs and build_report — plus tag.list's filters and
doc.upsert_block — against a real offscreen MainWindow (the `control_surface`
fixture). The verbs that WAIT (procedure.wait, procedure.build_report,
doc.upsert_block) are dispatched from a worker thread while the test thread pumps
the Qt loop, as the local API's threadpool would call them."""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui

TINY = '''"""Tiny — a control-surface test procedure."""
ID = "tiny"
TITLE = "Tiny"
HEADING = "Tiny"
SINKS = {"x": {"dtype": "float", "unit": "", "required": False}}
PARAMS = {"count": 3, "gain": {"value": 1.5, "unit": "V", "label": "Gain"},
          "loud": True, "who": "a"}

from ferrodac.procedures import on_tag


@on_tag(kind="tiny")
def run(ctx, tag):
    ctx.status("tiny ran")
'''

NEW_VERBS = ("procedure.configure", "procedure.run_again", "procedure.resolve_block",
             "procedure.trust", "procedure.import", "procedure.library_diff",
             "procedure.update_from_library", "procedure.wait", "procedure.runs",
             "procedure.build_report", "doc.upsert_block")


def _json(v):
    """The value must survive the local API's strict JSON (no NaN / Infinity)."""
    return json.loads(json.dumps(v, allow_nan=False))


def _pump(qapp, cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _off_gui(qapp, fn, timeout=30.0):
    """Run ``fn()`` on a worker thread (the local API's threadpool) while this, the
    GUI thread, keeps the event loop going; return its value or raise its error."""
    box: dict = {}

    def target():
        try:
            box["v"] = fn()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the test thread
            box["e"] = exc
    th = threading.Thread(target=target, daemon=True)
    th.start()
    assert _pump(qapp, lambda: not th.is_alive(), timeout), "the verb did not return"
    if "e" in box:
        raise box["e"]
    return box["v"]


def _idle(qapp, w, timeout=30.0):
    assert _pump(qapp, lambda: w.procedures.runner.wait_idle(0.01), timeout)


def _tiny(qapp, w, s, tmp_path, *, enable=True):
    """Import the tiny procedure, add a trusted instance and switch it on."""
    src = tmp_path / "src" / "tiny.py"
    src.parent.mkdir(exist_ok=True)
    src.write_text(TINY, encoding="utf-8")
    info = s.dispatch("procedure.import", {"path": str(src)})
    assert info["id"] == "tiny" and info["source"] == "project" and not info["error"]
    pid = s.dispatch("procedure.add", {"template": "tiny", "trust": True})["id"]
    if enable:
        s.dispatch("procedure.enable", {"id": pid, "on": True})
        assert _pump(qapp, lambda: getattr(w.procedures.state(pid), "enabled", False))
    return pid, src


def test_the_new_verbs_describe_themselves(control_surface):
    _w, s = control_surface
    verbs = {v["name"]: v for v in s.describe("admin")["verbs"]}
    for name in NEW_VERBS:
        v = verbs[name]
        assert v["description"] and v["returns"] and v["params"], name
    for name in NEW_VERBS[:-1]:
        want = "read" if name in ("procedure.wait", "procedure.runs",
                                  "procedure.library_diff") else "admin"
        assert verbs[name]["scope"] == want, name
    assert verbs["doc.upsert_block"]["scope"] == "control"
    assert verbs["procedure.update_from_library"]["destructive"] is True
    assert not any(verbs[n]["destructive"] for n in NEW_VERBS
                   if n != "procedure.update_from_library")
    for name in ("tag.list", "sample.current"):
        assert verbs[name]["params"] and verbs[name]["returns"], name
    # the read scope sees the queries, not the commands
    read = {v["name"] for v in s.describe("read")["verbs"]}
    assert {"procedure.wait", "procedure.runs", "procedure.library_diff"} <= read
    assert "procedure.build_report" not in read and "procedure.trust" not in read
    _json(s.describe("admin"))


def test_configure_sets_and_refuses_like_the_dialog(qapp, control_surface, tmp_path):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    pid, _src = _tiny(qapp, w, s, tmp_path, enable=False)
    out = s.dispatch("procedure.configure", {
        "id": pid, "name": "Tiny A", "heading": "Results", "doc": "notes/log.md",
        "params": {"count": "2 * 4", "gain": 2, "loud": "no", "who": "b"},
        "watch": {"t0": 1000.0, "t1": None}})
    _json(out)
    assert out["name"] == "Tiny A" and out["heading"] == "Results"
    assert out["doc"] == "notes/log.md" and out["watch"] == {"t0": 1000.0, "t1": None}
    assert out["params"] == {"count": 8, "gain": 2.0, "loud": False, "who": "b"}
    assert isinstance(out["params"]["count"], int)
    assert isinstance(out["params"]["gain"], float)
    # params merge: the ones not named keep their value; null resets one; a value
    # equal to the template's default is no override
    out = s.dispatch("procedure.configure", {"id": pid,
                                             "params": {"count": None, "gain": 1.5}})
    assert out["params"] == {"loud": False, "who": "b"}
    assert s.dispatch("procedure.configure", {"id": pid, "watch": "live"})["watch"] \
        == "live"
    assert w.procedures.entry(pid)["watch"] == "live"
    before = dict(w.procedures.entry(pid))
    bad = [({"params": {"nope": 1}}, "not declared"),
           ({"params": {"count": 1.5}}, "whole number"),
           ({"params": {"count": "lots"}}, "whole number"),
           ({"params": {"loud": 1}}, "true or false"),
           ({"params": {"gain": "x"}}, "number"),
           ({"params": [1]}, "object"),
           ({"watch": "sometimes"}, "watch must be"),
           ({"watch": {"t0": 5, "t1": 4}}, "t0 < t1"),
           ({"watch": {"t1": 5}}, "needs 't0'"),
           ({"watch": {"t0": 5, "until": 9}}, "only 't0' and 't1'"),
           ({"doc": "../outside.md"}, "escapes project"),
           ({"doc": "/abs/log.md"}, "relative"),
           ({"name": "  "}, "non-empty"),
           ({}, "nothing to change"),
           ({"name": "ok", "watch": "sometimes"}, "watch must be")]
    for extra, match in bad:
        with pytest.raises(ControlError, match=match):
            s.dispatch("procedure.configure", {"id": pid, **extra})
    assert w.procedures.entry(pid) == before           # a refusal changes nothing
    with pytest.raises(ControlError, match="no procedure instance"):
        s.dispatch("procedure.configure", {"id": "ghost", "name": "x"})


def test_run_again_wait_runs_and_resolve_block(qapp, control_surface, tmp_path):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    pid, _src = _tiny(qapp, w, s, tmp_path)
    with pytest.raises(ControlError, match="nothing has run yet"):
        s.dispatch("procedure.run_again", {"id": pid})
    with pytest.raises(ControlError, match="no run"):
        s.dispatch("procedure.wait", {"run_id": "nope", "timeout": 0.1})
    with pytest.raises(ControlError, match="run_id"):
        s.dispatch("procedure.wait", {"run_id": 7})
    first = s.dispatch("procedure.run", {"id": pid, "t": time.time() - 60})["run_id"]
    got = _off_gui(qapp, lambda: s.dispatch("procedure.wait",
                                            {"run_id": first, "timeout": 20}))
    _json(got)
    assert got["run_id"] == first and got["done"] is True
    assert [o["status"] for o in got["outcomes"]] == ["done"]
    assert got["outcomes"][0]["instance_id"] == pid
    # a finished run answers at once, even with timeout 0 (and on the GUI thread)
    assert s.dispatch("procedure.wait", {"run_id": first, "timeout": 0})["done"]
    again = s.dispatch("procedure.run_again", {"id": pid})["run_id"]
    assert again and again != first
    got = _off_gui(qapp, lambda: s.dispatch("procedure.wait",
                                            {"run_id": again, "timeout": 20}))
    assert got["done"] and got["outcomes"][0]["status"] == "done"
    ev = got["outcomes"][0]["event_id"]
    assert s.dispatch("procedure.run_again", {"id": pid, "event_id": ev})["run_id"]
    with pytest.raises(ControlError, match="no run of"):
        s.dispatch("procedure.run_again", {"id": pid, "event_id": "never-happened"})
    with pytest.raises(ControlError, match="trust"):
        s.dispatch("procedure.run_again", {"id": pid, "trust": "maybe"})
    _idle(qapp, w)
    # a run again re-uses its event's record (one per event): a second event adds one
    assert len(s.dispatch("procedure.runs", {"id": pid})) == 1
    s.dispatch("procedure.run", {"id": pid, "t": time.time() - 30})
    _idle(qapp, w)

    runs = s.dispatch("procedure.runs", {"id": pid})
    _json(runs)
    assert len(runs) == 2 and all(r["instance"] == pid and r["run_key"] for r in runs)
    assert runs[0]["event"]["id"] == ev
    assert runs[-1]["started"] >= runs[0]["started"]        # newest last
    assert [r["run_key"] for r in s.dispatch("procedure.runs", {"limit": 1})] == \
        [runs[-1]["run_key"]]
    with pytest.raises(ControlError, match="limit"):
        s.dispatch("procedure.runs", {"limit": 0})

    with pytest.raises(ControlError, match="not a hand-edited block.*none"):
        s.dispatch("procedure.resolve_block", {"id": pid, "block_id": "x:y",
                                               "replace": True})
    with pytest.raises(ControlError, match="'replace' must be"):
        s.dispatch("procedure.resolve_block", {"id": pid, "block_id": "x:y",
                                               "replace": "yes"})
    with pytest.raises(ControlError, match="missing required param 'replace'"):
        s.dispatch("procedure.resolve_block", {"id": pid, "block_id": "x:y"})


def test_resolve_block_forwards_keep_and_replace(qapp, control_surface, tmp_path,
                                                 monkeypatch):
    """The verb's gate and forwarding (the runner is stubbed here; its own Keep /
    Replace behaviour is covered by the procedures core tests): a block on the
    instance's edited list is accepted, Keep (replace false) is forwarded and answers
    run_id null, Replace is forwarded and answers the rewrite's run id."""
    from dataclasses import replace
    w, s = control_surface
    pid, _src = _tiny(qapp, w, s, tmp_path)
    host = w.procedures
    st = host.state(pid)
    monkeypatch.setattr(host, "state", lambda p: replace(st, edited_blocks=["b:1"]))
    calls = []
    monkeypatch.setattr(host.runner, "resolve_edited",
                        lambda p, b, r: calls.append((p, b, r)) or (None if not r
                                                                    else "run-1"))
    assert s.dispatch("procedure.resolve_block", {
        "id": pid, "block_id": "b:1", "replace": False}) == \
        {"ok": True, "block_id": "b:1", "replace": False, "run_id": None}
    assert s.dispatch("procedure.resolve_block", {
        "id": pid, "block_id": "b:1", "replace": True})["run_id"] == "run-1"
    assert calls == [(pid, "b:1", False), (pid, "b:1", True)]


def test_trust_rearms_a_changed_file(qapp, control_surface, tmp_path):
    from ferrodac.procedures import Status
    w, s = control_surface
    pid, _src = _tiny(qapp, w, s, tmp_path)
    host = w.procedures
    with open(host.path(pid), "a", encoding="utf-8") as fh:
        fh.write("\n# edited after a git pull\n")
    host._reload(pid)
    assert _pump(qapp, lambda: getattr(host.state(pid), "status", None)
                 == Status.UNTRUSTED)
    assert s.dispatch("procedure.trust", {"id": pid}) == {"ok": True, "id": pid,
                                                           "trusted": True}
    assert _pump(qapp, lambda: host.state(pid).status == Status.ARMED)


def test_import_and_update_from_library(qapp, control_surface, tmp_path):
    from ferrodac.core.control import ControlError, ScopeError
    w, s = control_surface
    pid, src = _tiny(qapp, w, s, tmp_path, enable=False)
    proj_py = w.procedures.path(pid)
    # same name, other content: refused until replace: true (the old one kept .bak)
    other = tmp_path / "other" / "tiny.py"
    other.parent.mkdir()
    other.write_text(TINY + "\n# v2\n", encoding="utf-8")
    with pytest.raises(ControlError, match="replace.: true"):
        s.dispatch("procedure.import", {"path": str(other)})
    info = s.dispatch("procedure.import", {"path": str(other), "replace": True})
    _json(info)
    assert os.path.samefile(info["path"], proj_py)
    with open(proj_py + ".bak", encoding="utf-8") as fh:
        assert "# v2" not in fh.read()
    for bad, match in ((os.path.relpath(src), "absolute"),
                       (str(tmp_path / "missing.py"), "no procedure file"),
                       (str(tmp_path), "no procedure file")):
        with pytest.raises(ControlError, match=match):
            s.dispatch("procedure.import", {"path": bad})
    with pytest.raises(ControlError, match="replace"):
        s.dispatch("procedure.import", {"path": str(other), "replace": "maybe"})

    # tiny has no library copy
    assert s.dispatch("procedure.library_diff", {"id": pid}, scope="read") == \
        {"has_library": False, "differs": False, "files": []}
    with pytest.raises(ScopeError, match="confirm"):
        s.dispatch("procedure.update_from_library", {"id": pid})
    with pytest.raises(ControlError, match="no library copy"):
        s.dispatch("procedure.update_from_library", {"id": pid}, confirm=True)

    # pumpdown has one: an edited project copy differs; the update keeps a .bak
    pd = s.dispatch("procedure.add", {"template": "pumpdown", "trust": True})["id"]
    path = w.procedures.path(pd)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n# my threshold tweak\n")
    w.procedures._refresh_library_state()
    diff = s.dispatch("procedure.library_diff", {"id": pd}, scope="read")
    assert diff["has_library"] and diff["differs"]
    assert "procedures/pumpdown.py" in diff["files"]
    with pytest.raises(ScopeError):
        s.dispatch("procedure.update_from_library", {"id": pd}, scope="control",
                   confirm=True)
    out = s.dispatch("procedure.update_from_library", {"id": pd}, confirm=True)
    _json(out)
    assert out["ok"] and out["id"] == pd
    assert "procedures/pumpdown.py.bak" in out["backups"]
    with open(path, encoding="utf-8") as fh:
        assert "my threshold tweak" not in fh.read()
    assert not s.dispatch("procedure.library_diff", {"id": pd})["differs"]


def test_build_report(qapp, control_surface, tmp_path, monkeypatch):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    host = w.procedures
    pid, _src = _tiny(qapp, w, s, tmp_path)
    now = time.time()
    monkeypatch.setattr(host, "campaign_span", lambda: None)
    with pytest.raises(ControlError, match="no campaign span"):
        s.dispatch("procedure.build_report", {})
    for bad, match in (({"t1": now}, "'t1' needs 't0'"),
                       ({"t0": now, "t1": now - 5}, "t0 < t1"),
                       ({"t0": "soon"}, "number"),
                       ({"t0": now - 60, "timeout": -1}, ">= 0")):
        with pytest.raises(ControlError, match=match):
            s.dispatch("procedure.build_report", bad)
    # a tiny trigger inside the window: the report replays it
    s.dispatch("tag.add", {"label": "go", "kind": "tiny", "t": now - 1800})
    _idle(qapp, w)
    out = _off_gui(qapp, lambda: s.dispatch(
        "procedure.build_report", {"t0": now - 3600, "t1": now, "timeout": 20}))
    _json(out)
    assert out["t0"] == now - 3600 and out["t1"] == now and out["instances"] == 1
    assert out["outcomes"] and all(o["instance_id"] == pid for o in out["outcomes"])
    assert {o["status"] for o in out["outcomes"]} <= {"done", "skipped"}
    # no window given: the campaign span (an open span ends now)
    monkeypatch.setattr(host, "campaign_span", lambda: (now - 600.0, now))
    out = _off_gui(qapp, lambda: s.dispatch("procedure.build_report", {"timeout": 20}))
    assert (out["t0"], out["t1"]) == (now - 600.0, now)
    _idle(qapp, w)
    # a paused host refuses before waiting
    monkeypatch.setattr(w, "resolver", None)
    with pytest.raises(ControlError, match="durable store disabled"):
        s.dispatch("procedure.build_report", {"t0": now - 60})


def test_tag_list_filters(control_surface):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    markers = w.dashboard.markers
    proj = w._project_mgr.active.id
    t = 1_700_000_000.0
    a = s.dispatch("tag.add", {"label": "a", "kind": "note", "t": t})["id"]
    b = s.dispatch("tag.add", {"label": "b", "kind": "alarm", "t": t + 100})["id"]
    r = s.dispatch("tag.add", {"label": "r", "kind": "note", "t": t + 200,
                               "t_end": t + 400, "refs": ["procedure:p1"]})["id"]
    d = s.dispatch("tag.add", {"label": "d", "kind": "note", "t": t + 300})["id"]
    s.dispatch("tag.remove", {"id": d}, confirm=True)
    # no filter: exactly what tag.list always answered
    assert s.dispatch("tag.list", scope="read") == \
        markers.to_list(include_unparsed=False)
    assert s.dispatch("tag.list", {"include_deleted": True}) == \
        markers.to_list(include_unparsed=False)

    def ids(**p):
        out = s.dispatch("tag.list", p, scope="read")
        _json(out)
        return {x["id"] for x in out if x["id"] in (a, b, r, d)}
    assert ids(kind="note") == {a, r, d}
    assert ids(kind="note", include_deleted=False) == {a, r}
    assert ids(t0=t + 50, t1=t + 150) == {b}
    assert ids(t0=t + 350, t1=t + 360) == {r}            # inside the region
    assert ids(t0=t + 250, t1=t + 310) == {r, d}
    assert ids(t0=t + 250, t1=t + 310, include_deleted=False) == {r}
    assert ids(t0=t + 401) == set()
    assert ids(t1=t + 50) == {a}
    assert ids(ref="procedure:p1") == {r}
    assert ids(ref=f"project:{proj}") == ids(project=proj)
    assert ids(project="nope") == set()
    # an OPEN sample span (mounted now) runs on: it overlaps any later window
    smp = s.dispatch("sample.add", {"name": "S"}, scope="control")["id"]
    span = s.dispatch("sample.set_current", {"id": smp}, scope="control")["tag"]
    later = s.dispatch("tag.list", {"t0": time.time() + 3600, "kind": "sample"})
    assert [x["id"] for x in later] == [span]
    assert [x["id"] for x in s.dispatch("tag.list", {"ref": f"sample:{smp}"})] == [span]
    for bad, match in (({"ref": "bogus:1"}, "bad ref"), ({"ref": "sample:"}, "bad ref"),
                       ({"t0": 5, "t1": 1}, "t0 <= t1"), ({"t0": "x"}, "number"),
                       ({"kind": 3}, "string"), ({"include_deleted": "nope"}, "true")):
        with pytest.raises(ControlError, match=match):
            s.dispatch("tag.list", bad, scope="read")


def test_doc_upsert_block(qapp, control_surface):
    from ferrodac.core.control import ControlError
    w, s = control_surface
    project = w._project_mgr.active
    readme = project.readme_path
    if os.path.exists(readme):
        os.remove(readme)

    def upsert(**p):
        return _off_gui(qapp, lambda: s.dispatch("doc.upsert_block", p,
                                                 scope="control"))

    def text(path=readme):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    out = upsert(heading="Results", block_id="agent:1", body="first")
    _json(out)
    assert out["action"] == "heading_created" and out["name"] == "README.md"
    assert out["changed"] and out["block_id"] == "agent:1" and out["line"] > 0
    assert "## Results" in text() and "first" in text()
    assert text().startswith(f"# {project.name}")          # the starter README
    out = upsert(heading="Results", block_id="agent:1", body="second")
    assert out["action"] == "replaced"
    assert "second" in text() and "first" not in text()
    assert text().count('ferrodac:block id="agent:1"') == 1
    # a person edits the block: kept (not an error) unless forced
    edited = text().replace("second", "second, checked by hand")
    with open(readme, "w", encoding="utf-8") as fh:
        fh.write(edited)
    out = upsert(heading="Results", block_id="agent:1", body="third")
    assert out["action"] == "kept_edited" and not out["changed"]
    assert "checked by hand" in text()
    out = upsert(heading="Results", block_id="agent:1", body="third", force=True)
    assert out["action"] == "replaced" and "third" in text()
    assert "checked by hand" not in text()
    # a second block under an existing heading of a docs/ file
    os.makedirs(os.path.join(project.path, "docs"), exist_ok=True)
    notes = os.path.join(project.path, "docs", "notes.md")
    with open(notes, "w", encoding="utf-8") as fh:
        fh.write("# Notes\n\n## Runs\n\nhand text\n")
    out = upsert(name="docs/notes.md", heading="runs", block_id="agent:2", body="x")
    assert out["action"] == "inserted" and out["name"] == "docs/notes.md"
    assert text(notes).startswith("# Notes\n\n## Runs\n\nhand text\n")
    # refusals: a doc ending in an open code fence, a bad block id / name / type
    with open(notes, "a", encoding="utf-8") as fh:
        fh.write("\n```\nsomeone is typing\n")
    with pytest.raises(ControlError, match="not placed.*unclosed code fence"):
        upsert(name="docs/notes.md", heading="Elsewhere", block_id="agent:3", body="y")
    for bad, match in (({"block_id": 'a"b'}, "cannot sit in a marker"),
                       ({"block_id": "a--b"}, "cannot sit in a marker"),
                       ({"block_id": ""}, "must not be empty"),
                       ({"heading": " "}, "must not be empty"),
                       ({"body": 5}, "'body' must be a string"),
                       ({"name": "../x.md"}, "escapes project"),
                       ({"name": "data.csv"}, "not a markdown"),
                       ({"force": "maybe"}, "true or false")):
        p = {"heading": "H", "block_id": "ok", "body": "b", **bad}
        with pytest.raises(ControlError, match=match):
            upsert(**p)
    with pytest.raises(ControlError, match="missing required param 'body'"):
        s.dispatch("doc.upsert_block", {"heading": "H", "block_id": "x"})


def test_query_params_may_arrive_as_strings(control_surface):
    """``GET /query/<verb>?k=v`` hands every param to the verb as a str (the local API
    builds the payload from the query string): the typed read params accept their
    string forms — and still refuse anything that is not one."""
    from ferrodac.core.control import ControlError
    w, s = control_surface
    live = s.dispatch("tag.add", {"label": "live"}, scope="control")["id"]
    gone = s.dispatch("tag.add", {"label": "gone"}, scope="control")["id"]
    s.dispatch("tag.remove", {"id": gone}, scope="admin", confirm=True)

    def ids(rows):
        return {d["id"] for d in rows}
    assert gone in ids(s.dispatch("tag.list", {"include_deleted": "true"}, scope="read"))
    assert ids(s.dispatch("tag.list", {"include_deleted": "false"}, scope="read")) == \
        ids(s.dispatch("tag.list", {"include_deleted": False}, scope="read"))
    assert gone not in ids(s.dispatch("tag.list", {"include_deleted": "FALSE"},
                                      scope="read"))
    assert live in ids(s.dispatch("tag.list", {"t0": "0", "t1": str(time.time() + 1)},
                                  scope="read"))
    with pytest.raises(ControlError, match="include_deleted"):
        s.dispatch("tag.list", {"include_deleted": "nope"}, scope="read")
    assert s.dispatch("procedure.runs", {"limit": "1"}, scope="read") == []
    assert s.dispatch("procedure.runs", {"limit": None}, scope="read") == []
    for bad in ("0", "x", 0, 1.5, True):
        with pytest.raises(ControlError, match="limit"):
            s.dispatch("procedure.runs", {"limit": bad}, scope="read")
    t = str(int(time.time()))
    assert s.dispatch("sample.current", {"t": t}, scope="read")["t"] == float(t)
