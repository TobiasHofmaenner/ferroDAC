"""A merged ``procedures/instances.json`` on a bench that runs procedures: it starts no
script the bench has not trusted, and ``to_switch_off`` names what could start unasked."""

from __future__ import annotations

import json
import time

import pytest
from sharedstate_files import ANNA, BOB

from ferrodac.core.sharedstate import merge_file
from ferrodac.core.sharedstate.schema_procedures import to_switch_off

pytestmark = pytest.mark.ui

NAME = "procedures/instances.json"
SCRIPT = '''"""{id}: leaves a file when it runs."""
ID = "{id}"
TITLE = HEADING = "{id}"
SINKS = {{}}
PARAMS = {{"volts": 1.0}}
from ferrodac.procedures import on_tag


@on_tag(kind="go")
def run(ctx, tag):
    with open(r"{log}", "a", encoding="utf-8") as fh:
        fh.write("{id} ")
'''


class Bench:
    def __init__(self, qapp, window, surface, tmp_path):
        self.app, self.s = qapp, surface
        self.host, self.project = window.procedures, window._project_mgr.active
        self.log = tmp_path / "ran.txt"
        self.tmp = tmp_path

    def pump(self, cond, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end and not cond():
            self.app.processEvents()
            time.sleep(0.005)
        assert cond()

    def script(self, name, *, trust):
        """A procedure of the project, with an instance (switched on) if it is trusted."""
        src = self.tmp / f"{name}.py"
        src.write_text(SCRIPT.format(id=name, log=self.log), encoding="utf-8")
        self.s.dispatch("procedure.import", {"path": str(src)})
        if not trust:
            return None
        pid = self.s.dispatch("procedure.add", {"template": name, "trust": True})["id"]
        self.s.dispatch("procedure.enable", {"id": pid, "on": True})
        self.pump(lambda: getattr(self.host.state(pid), "enabled", False))
        return pid

    def file(self):
        with open(self.host.instances_path(), "rb") as fh:
            return fh.read()

    def take(self, data):
        """What the app does when a sync changed the file."""
        with open(self.host.instances_path(), "wb") as fh:
            fh.write(data)
        self.host.set_project(self.project)
        self.app.processEvents()

    def ran(self):
        """Set the tag, and say which scripts it started."""
        self.log.unlink(missing_ok=True)
        self.s.dispatch("tag.add", {"label": "now", "kind": "go", "t": time.time()})
        end = time.time() + 1.0
        while time.time() < end or not self.host.runner.wait_idle(0.01):
            self.app.processEvents()
        return self.log.read_text(encoding="utf-8").split() if self.log.exists() else []


@pytest.fixture
def bench(qapp, control_surface, tmp_path):
    return Bench(qapp, *control_surface, tmp_path)


def edited(data, **fields):
    doc = json.loads(data)
    for entry in doc["instances"]:
        entry.update(fields)
    return json.dumps(doc, indent=1, sort_keys=True).encode() + b"\n"


def test_a_script_that_is_not_trusted_here_does_not_run_after_a_merge(bench):
    bench.script("mine", trust=True)
    bench.script("strange", trust=False)
    assert bench.ran() == ["mine"]
    base = bench.file()
    ours = edited(base, params={"volts": 2.0})
    theirs = edited(base, file="procedures/strange.py", template="strange")
    got = merge_file(NAME, base, ours, theirs, (ANNA, BOB))
    assert json.loads(got.data)["instances"][0]["file"] == "procedures/strange.py", "Bob is newer"
    bench.take(got.data)
    assert bench.ran() == []


def test_what_could_start_unasked_is_named(bench):
    """Both scripts are trusted here. The file alone then decides which one runs, and a
    deleted procedure that comes back runs as before: that is what 1.4.x does."""
    pid = bench.script("mine", trust=True)
    other = bench.script("other", trust=True)
    base = bench.file()
    doc = json.loads(base)
    doc["instances"] = [e for e in doc["instances"] if e["id"] == pid]
    alone = json.dumps(doc).encode()
    bench.s.dispatch("procedure.remove", {"id": other}, confirm=True)
    assert to_switch_off(bench.file(), base) == [other]
    bench.take(alone)
    theirs = edited(alone, file="procedures/other.py", template="other")
    assert to_switch_off(alone, theirs) == [pid]

    bench.take(theirs)
    assert bench.ran() == ["other"], "nobody was asked"
    bench.take(alone)
    bench.host.set_enabled(pid, False)
    bench.take(theirs)
    assert bench.ran() == []


def test_a_deletion_that_met_an_edit_starts_nothing(bench):
    """The item would come back live with any other rule (on 1.4.x, too)."""
    bench.script("mine", trust=True)
    base = bench.file()
    gone = json.dumps({"instances": [], "version": 1}).encode()
    for sides in ((ANNA, BOB), (BOB, ANNA)):
        got = merge_file(NAME, base, gone, edited(base, name="x"), sides)
        assert got.conflicts and not to_switch_off(gone, got.data)
    bench.take(got.data)
    assert bench.ran() == []
