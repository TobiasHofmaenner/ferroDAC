"""``project.to_decide``, ``project.decide`` and ``project.decide_delete`` (ui/decideverbs.py) in a
real window: they do what the window does, and a caller gets no further than his scope."""

from __future__ import annotations

import json
import os
import types

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core.control import ControlError, ScopeError
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.ui.appcontrol import build_control_surface
from ferrodac.ui.deciding import Deciding
from tests.harness.deciding import ask, dropped, looked, ranged, still, titled
from tests.harness.two_windows import PID, Bench, Hub, chart, layout_doc, pump

pytestmark = pytest.mark.ui
MAIN, PROCEDURES = "layouts/Main.json", "procedures/instances.json"
GAUGE = {"id": "gauge-1", "kind": "gauge", "title": "Load lock", "state": {
    "min": 0.0, "max": 100.0, "step": 0.0, "decimals": 1, "zones": "", "marker": None}}


@pytest.fixture
def b(qapp, make_window, tmp_path, monkeypatch):
    """A PC, with the three verbs as ``b.ask(scope, verb, **payload)``."""
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.02, 0.05))
    for name in ("LOOK_MS", "SHOW_MS", "WAIT_MS"):
        monkeypatch.setattr(Deciding, name, 20)
    it = Bench(qapp, make_window, Hub({"Main": layout_doc([chart(1), chart(2), GAUGE]),
                                       "Other": layout_doc([chart(9)])}), "A", tmp_path / "A")
    it.deliver()
    bridge, it.w._gui_bridge = it.w._gui_bridge, types.SimpleNamespace(
        post_and_wait=lambda fn, **_kw: fn())           # (this is the window's thread)
    surface = build_control_surface(it.w)
    it.w._gui_bridge = bridge
    it.ask = lambda scope, verb, confirm=False, **payload: surface.dispatch(
        verb, payload, scope=scope, confirm=confirm)
    it.names = lambda scope: {v["name"] for v in surface.describe(scope)["verbs"]}
    return it


def rows(b, **wanted) -> list:
    return [r for r in b.ask("read", "project.to_decide")["rows"]
            if all(r[k] == v for k, v in wanted.items())]


def n_of(row, text) -> int:
    return next(c["n"] for c in row["choices"] if c["text"] == text)


def test_who_may_call_what(b):
    ours = {"project.to_decide", "project.decide", "project.decide_delete"}
    assert ours & b.names("read") == {"project.to_decide"}
    assert ours & b.names("control") == ours - {"project.decide_delete"}
    assert ours <= b.names("admin")


def test_a_question_is_read_and_decided(b):
    ask(b, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    got = b.ask("read", "project.to_decide")
    (row,) = got["rows"]
    assert got["project"] == {"id": PID, "name": "Shared"} and got["to_decide"] == 1
    assert json.loads(json.dumps(got)) == got               # (it goes over the wire)
    assert row["kind"] == "question" and row["mine"]
    assert row["title"] == "Chart “theirs 1” › title"
    assert [(c["text"], c["in_use"], c["possible"], c["deletes"]) for c in row["choices"]] == [
        ("“theirs 1”", True, True, False), ("“mine 1”", False, True, False)]
    with pytest.raises(ScopeError):
        b.ask("read", "project.decide", id=row["id"], choice="keep")
    with pytest.raises(ControlError, match="no choice 7: one of"):
        b.ask("control", "project.decide", id=row["id"], choice=7)
    done = b.ask("control", "project.decide", id=row["id"], choice=n_of(row, "“mine 1”"))
    assert done == {"ok": True, "text": "“mine 1” is in use. It goes to every PC.",
                    "switched_off": []}
    b.idle()
    assert b.filed()["chart-1"] == json.loads(b.hub.record["layouts"]["Main"])[
        "layout"]["panels"][0]["title"] == "mine 1"
    assert pump(b.qapp, cond=lambda: b.shown()["chart-1"] == "mine 1")      # (no window is open)
    with pytest.raises(ControlError, match="nothing to decide with the id"):
        b.ask("control", "project.decide", id=row["id"], choice=0)          # a second time
    assert not rows(b) and looked(b).count == 0


def test_keep_and_what_was_typed_meanwhile(b):
    ask(b, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    ask(b, MAIN, titled("chart-2", "mine 2"), titled("chart-2", "theirs 2"))
    b.reopen()
    one, two = (next(iter(rows(b, title=f"Chart “theirs {n}” › title"))) for n in (1, 2))
    assert b.ask("control", "project.decide", id=one["id"], choice="keep")["ok"]
    assert b.filed()["chart-1"] == "theirs 1"
    b.title("chart-2", "typed just now", save=False)
    with pytest.raises(ControlError, match="You have changed this since. Please choose again."):
        b.ask("control", "project.decide", id=two["id"], choice=n_of(two, "“mine 2”"))
    assert b.filed()["chart-2"] == "typed just now"


def test_what_deletes_something_needs_the_other_verb(b):
    ask(b, MAIN, dropped("gauge-1"), ranged(5.0))
    (row,) = rows(b)
    (away,) = [c for c in row["choices"] if c["deletes"]]
    with pytest.raises(ControlError, match="project.decide_delete does that"):
        b.ask("admin", "project.decide", id=row["id"], choice=away["n"])
    with pytest.raises(ScopeError):
        b.ask("control", "project.decide_delete", id=row["id"], confirm=True)
    with pytest.raises(ScopeError):                         # (admin, and nobody has confirmed it)
        b.ask("admin", "project.decide_delete", id=row["id"])
    assert "gauge-1" in b.filed()
    done = b.ask("admin", "project.decide_delete", id=row["id"], confirm=True)
    assert done["text"] == "The gauge “Load lock” is deleted. It goes to every PC."
    assert "gauge-1" not in b.filed()
    ask(b, MAIN, titled("chart-1", "x"), titled("chart-1", "y"))
    (row,) = rows(b)
    with pytest.raises(ControlError, match="none of its choices deletes anything"):
        b.ask("admin", "project.decide_delete", id=row["id"], confirm=True)


def test_a_whole_layout_that_is_open_during_a_recording(b):
    ask(b, MAIN, None, titled("chart-1", "theirs"))
    (row,) = rows(b)
    b.w._recording._open_mid = "rec"
    with pytest.raises(ControlError, match="Not now: a recording is running"):
        b.ask("admin", "project.decide_delete", id=row["id"], confirm=True)
    b.w._recording._open_mid = None
    assert os.path.exists(b.path())
    b.ask("admin", "project.decide_delete", id=row["id"], confirm=True)
    assert not os.path.exists(b.path()) and b.w._active_layout_path == b.path("Other")


def test_a_procedure_needs_admin(b):
    """Like everything else here that can move an instrument, and nobody may say himself that
    he is one."""
    host = b.w.procedures
    pid = host.add("pumpdown", trust=True)
    assert host.set_enabled(pid, True, trust=True)
    ask(b, PROCEDURES, lambda d: d["instances"][0].update(file="procedures/a.py"),
        lambda d: d["instances"][0].update(file="procedures/b.py"))
    (row,) = rows(b)
    n = next(c["n"] for c in row["choices"] if not c["in_use"])
    for more in ({}, {"_scope": "admin"}):
        with pytest.raises(ScopeError, match="needs scope 'admin'"):
            b.ask("control", "project.decide", id=row["id"], choice=n, **more)
    host.runner._log(b.project.path)._data["enabled"][pid] = True
    done = b.ask("admin", "project.decide", id=row["id"], choice=n)
    assert done["switched_off"] and not host.runner._log(b.project.path).enabled(pid)


def test_a_copy_and_the_files_that_are_back(b):
    copy = "conflicts/Plan (CRYO-PC 2026-12-31 11112222).md"
    for rel in (copy, "docs/Plan.md", "docs/Parts.md"):
        os.makedirs(os.path.dirname(b.project.file_path(rel)), exist_ok=True)
        with open(b.project.file_path(rel), "w", encoding="utf-8") as fh:
            fh.write("text")
    b.w._project_sync._put_back[PID] = ["docs/Parts.md"]
    (kept,), (back,) = rows(b, kind="copy"), rows(b, kind="back")
    assert kept["file"] == copy
    for row, choice, why in ((kept, "keep", "a copy stays until"), (back, 0, "only 'keep'")):
        with pytest.raises(ControlError, match=why):
            b.ask("control", "project.decide", id=row["id"], choice=choice)
    with pytest.raises(ScopeError):
        b.ask("control", "project.decide_delete", id=kept["id"], confirm=True)
    assert b.ask("admin", "project.decide_delete", id=kept["id"], confirm=True)["ok"]
    assert not os.path.exists(b.project.file_path(copy))
    assert b.ask("control", "project.decide", id=back["id"], choice="keep")["ok"]
    assert os.path.exists(b.project.file_path("docs/Parts.md")) and not rows(b)


def test_an_answer_that_could_not_be_written(b):
    """``ok`` is never said when nothing was decided."""
    ask(b, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    (row,) = rows(b)
    b.title("chart-2", "typed", save=False)
    b.w._do_autosave = lambda: False
    with pytest.raises(ControlError, match="Not done: your last change could not be saved"):
        b.ask("control", "project.decide", id=row["id"], choice=n_of(row, "“mine 1”"))
    still(b)
    assert b.filed()["chart-1"] == "theirs 1" and rows(b)


def test_another_project_and_none(b):
    ask(b, MAIN, titled("chart-1", "mine 1"), titled("chart-1", "theirs 1"))
    (row,) = rows(b)
    b.w._switch_project(next(p.id for p in b.w._project_mgr.projects() if p.id != PID))
    with pytest.raises(ControlError, match="nothing to decide with the id"):
        b.ask("control", "project.decide", id=row["id"], choice="keep")
    b.w._project_mgr._active = None
    with pytest.raises(ControlError, match="no active project"):
        b.ask("read", "project.to_decide")
