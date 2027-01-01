"""``core/sharedstate/table.py`` has a row for every file the app writes into a project.

A file without one is BYTES: kept, never merged. For a file the app starts to write that
has to be a decision, so two tests look for such files: one uses the app and looks what
is in the project's folder then, the other one reads the names in the source.
"""

from __future__ import annotations

import ast
import base64
import os
import pathlib
import re

import pytest

from ferrodac.core.sharedstate import (
    BYTES,
    CODE,
    DOCUMENT,
    MANAGED,
    REGENERABLE,
    TYPED,
    classify,
    dump,
)
from ferrodac.core.sharedstate.files import matches
from ferrodac.core.sharedstate.table import TABLE


def has_a_row(relpath):
    return any(matches(glob, relpath) for glob, _ in TABLE)


@pytest.mark.parametrize("relpath, kind", [
    ("project.json", TYPED), ("sources.json", TYPED), ("source_names.json", TYPED),
    ("source_colors.json", TYPED), ("procedures/instances.json", TYPED),
    ("layouts/Main.json", TYPED), ("layouts/B\u00e4nke [1].json", TYPED),
    ("README.md", DOCUMENT), ("docs/notes.md", DOCUMENT), ("docs/a/b.txt", DOCUMENT),
    ("docs/manual.pdf", BYTES), ("papers/x.pdf", BYTES), ("media/1_flange.png", BYTES),
    ("procedures/pumpdown.py", CODE), ("procedures/pumpdown.md", CODE),
    ("procedures/templates/report.md", CODE), ("procedures/ramp (copy from A 1).py", CODE),
    ("procedures/pumpdown.py.bak", BYTES), ("procedures/templates/report.md.bak", BYTES),
    ("procedures/instances.json.bad-20261224-101112", BYTES),
    ("reports/procedures/1/2/plot.png", REGENERABLE), ("reports/procedures/1/r.md", REGENERABLE),
    ("reports/run_2026-12-24T09-54-52/manifest.json", BYTES), ("reports/x/readme.md", BYTES),
    (".gitignore", MANAGED),
    # what a merge could not merge, whatever it was
    ("conflicts/docs/notes (A 2026-12-31 3dcbad9c).md", BYTES), ("conflicts/readme.txt", BYTES),
    ("conflicts/layouts/Main (A 2026-12-31 3dcbad9c).json", BYTES),
    ("conflicts/reports/procedures/1/r (A 2026-12-31 3dcbad9c).md", BYTES),
    ("docs/conflicts/notes.md", DOCUMENT),
    # what was put aside is no layout and no project any more
    ("layouts/Main.json.restore-failed-20261224-101112", BYTES),
    ("working.json.restore-failed-20261224-101112-2", BYTES),
    ("project (copy from Durga 2026-12-24).json", BYTES),
    ("docs/notes (copy from Durga 2026-12-24).md", DOCUMENT),
    # (this one the app does list as a layout)
    ("layouts/Main (copy from Durga 2026-12-24).json", TYPED),
])
def test_what_the_files_of_a_project_are(relpath, kind):
    assert classify(relpath).name == kind and has_a_row(relpath)


@pytest.mark.parametrize("relpath", [
    "layouts/old/Main.json", "docs/project.json", "Layouts/Main.json", "samples.json",
    "procedures/x/instances.json"])
def test_a_typed_file_is_one_at_its_own_place_only(relpath):
    assert classify(relpath).name != TYPED


def test_a_typed_file_has_what_the_engine_needs():
    typed = [kind for _, kind in TABLE if kind.name == TYPED]
    assert len(typed) == 6
    for kind in typed:
        assert kind.schema is not None and kind.label
        if kind.empty is not None:
            assert dump(kind, kind.empty).startswith(b"{")


def test_every_file_the_app_leaves_in_a_project_has_a_row(qapp, control_surface, tmp_path,
                                                          monkeypatch):
    """The app in use. What git would take along is what the merge gets to see."""
    from qtpy.QtWidgets import QInputDialog, QMessageBox

    from ferrodac.core import channelcolors
    from ferrodac.core.projectgit import ProjectRepo
    w, s = control_surface
    p = w._project_mgr.active

    def do(verb, **args):
        return s.dispatch(verb, args, scope="admin", confirm=True)
    p.ensure_readme()
    do("project.set_description", description="x")
    do("project.set_span", t0=1764570000.0, t1=1764580000.0)
    p.add_window("Night", 1.0, 2.0)
    p.set_sources([{"key": "a/1"}])
    p.set_source_name("a/1", "Ion")
    channelcolors.write(p.path, {"a/1": "#112233"})
    do("layout.add_panel", kind="gauge")
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Bench 1", True))
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    w._on_add_layout()
    w._do_autosave()
    do("doc.append", name="notes.md", text="x")
    do("media.add_photo", data_b64=base64.b64encode(b"x").decode(), ext="png")
    do("procedure.add", template="pumpdown", trust=True)
    script = os.path.join(p.path, "procedures", "pumpdown.py")
    changed = tmp_path / "pumpdown.py"
    with open(script, encoding="utf-8") as fh:
        changed.write_text(fh.read() + "\n# x\n", encoding="utf-8")
    do("procedure.import", path=str(changed), replace=True)
    w.procedures._set_aside(w.procedures.instances_path(), ["a test"])
    for name in p.layouts():
        w._quarantine_session(p.layout_path(name))
    git = ProjectRepo(p.path)
    git.init()
    git.ensure_ignore()
    found = sorted(filter(None, git._git("ls-files", "-co", "--exclude-standard",
                                         "-z").stdout.split("\0")))
    assert {"project.json", "sources.json", "source_names.json", "source_colors.json",
            "procedures/instances.json", ".gitignore", "README.md"} <= set(found)
    assert any(f.startswith("layouts/") for f in found) and len(found) > 14, found
    assert [f for f in found if not has_a_row(f)] == [], "add a row to table.py"


#: Every file name in the source that is no name in a project's folder, and where the
#: file is. A new one belongs here or in table.py.
ELSEWHERE = {
    "*.json", "*.md", "*.txt",                              # filters of a file dialog
    "backup.json", "behind.json", "looked.json", "merge.json",      # .git/ferrodac
    "working.json", "local.json",                           # in a project, but git ignores them
    "benchmark.json", "export.csv", "export.json",          # where the user says
    "COPYING.GPLv2.txt", "LICENSE.txt", "SOURCE-OFFER.txt", "compounds.json",
    "ferrodac-extension.toml",                              # part of the app, or of a plugin
    "connector.json", "connectors.json", "device_meta.json", "device_secrets.json",
    "index.json", "installed.json", "projects.json", "python_devices.json", "registry.json",
    "samples.json", "session.json", "tag_view.json", "tags.json", "trusted.json",
    "zarr.json",                                            # config folder, store, data root
}
#: where the others are in a project
IN_A_PROJECT = {
    "instances.json": "procedures/instances.json", "manifest.json": "reports/x/manifest.json",
    "data.csv": "reports/x/data.csv", "tags.csv": "reports/x/tags.csv",
}


def test_every_file_name_in_the_source_is_accounted_for():
    root = pathlib.Path(__file__).resolve().parents[1] / "ferrodac"
    names: dict[str, set] = {}
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        texts = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (
            ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body and isinstance(n.body[0], ast.Expr)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in texts \
                    and len(n.value) < 60:
                for name in re.findall(
                        r"(?<![\w-])[\w*][\w.*-]*\.(?:json|jsonl|md|txt|csv|toml|yaml|yml|ini|db)\b",
                        n.value):
                    names.setdefault(name, set()).add(str(path.relative_to(root)))
    assert {"project.json", "instances.json", "source_colors.json"} <= names.keys()
    unknown = {name: where for name, where in names.items() if name not in ELSEWHERE
               and not has_a_row(IN_A_PROJECT.get(name, name))}
    assert unknown == {}, "a row in table.py, or a line in ELSEWHERE"
