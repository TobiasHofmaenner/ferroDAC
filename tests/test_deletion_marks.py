"""What ferroDAC deletes in a project it notes first (``core/gitnotes``). What is gone without
such a note counts as missing, and is put back: so an operation that forgets it brings the
file back, on every bench."""

from __future__ import annotations

import ast
import os
import shutil
from collections import Counter
from types import SimpleNamespace

import pytest

import ferrodac
from ferrodac.core import decisions, gitnotes
from ferrodac.core.projects import Project
from ferrodac.core.sharedstate import Side
from ferrodac.procedures.loader import remove_copy


def files_of(folder) -> set:
    return {os.path.relpath(os.path.join(d, n), folder).replace(os.sep, "/")
            for d, dirs, names in os.walk(folder) for n in names if ".git" not in d}


COPY = "conflicts/docs/notes (Ben 2026-12-31 a1b2c3d4).md"


@pytest.fixture
def project(tmp_path):
    p = Project.create(str(tmp_path / "Meßreihe 1"), "one")
    for rel in ("layouts/Main.json", "layouts/Second.json", "docs/notes.md", "docs/Übersicht.md",
                "reports/run_1/manifest.json", "reports/run_1/plots/a b.png",
                "reports/run_2/manifest.json", "media/a.mp4", "media/b.mp4",
                "procedures/bake.py", "procedures/bake.md", "procedures/templates/bake.txt",
                "procedures/other.py", COPY):
        path = os.path.join(p.path, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{}")
    p.set_source_name("dev/ch1", "Pressure")
    os.mkdir(os.path.join(p.path, ".git"))
    return p


def clips(p):
    """A recording was cut anew: the clip no tag shows any more goes."""
    from ferrodac.ui.app import MainWindow
    tag = SimpleNamespace(payload={"file": "media/b.mp4"})
    window = SimpleNamespace(dashboard=SimpleNamespace(markers=SimpleNamespace(
        snapshot=lambda: [tag])))
    assert MainWindow._delete_unreferenced_media(
        window, p.path, ["media/a.mp4", "media/b.mp4", "../x"]) == ["media/a.mp4"]


def kept_copy(p):
    """Somebody has looked at the version that was kept aside, and deletes it."""
    here = decisions.Here(p.path, Side(ref="a", by="Anna", bench="LAB-1", version="1.5.0"))
    [row] = decisions.look(here).copies
    assert row.rel == COPY and decisions.delete_copy(p, here, row) == ""


WAYS = {
    "delete a layout": (lambda p: p.delete_layout("Second"), ["layouts/Second.json"]),
    "rename a layout": (lambda p: p.rename_layout("Second", "Third"), ["layouts/Second.json"]),
    "a record without it": (lambda p: p.apply_record({**p.to_record(), "layouts": {"Main": "{}"}}),
                            ["layouts/Second.json"]),
    "delete a document": (lambda p: p.delete_doc("Übersicht.md"), ["docs/Übersicht.md"]),
    "rename a document": (lambda p: p.rename_doc("notes.md", "n.md"), ["docs/notes.md"]),
    "delete a recording": (lambda p: p.delete_recording(os.path.join(p.reports_dir, "run_1")),
                           ["reports/run_1/manifest.json", "reports/run_1/plots/a b.png"]),
    "the last channel name": (lambda p: p.set_source_name("dev/ch1", ""), ["source_names.json"]),
    "a clip nobody shows": (clips, ["media/a.mp4"]),
    "a procedure": (lambda p: remove_copy(os.path.join(p.path, "procedures", "bake.py")),
                    ["procedures/bake.md", "procedures/bake.py", "procedures/templates/bake.txt"]),
    "a kept copy": (kept_copy, [COPY]),
}


@pytest.mark.parametrize("way", WAYS)
def test_whatever_the_app_deletes_is_noted_before_it_goes(project, monkeypatch, way):
    (does, gone), before, there = WAYS[way], files_of(project.path), []

    def spied(real):
        def call(path, *a, **k):
            there.append(sorted(gitnotes.marks(project.path) or ()))
            return real(path, *a, **k)
        return call
    for module, name in ((os, "remove"), (os, "rename"), (shutil, "rmtree")):
        monkeypatch.setattr(module, name, spied(getattr(module, name)))
    does(project)
    assert sorted(before - files_of(project.path)) == sorted(gone)
    assert gitnotes.marks(project.path) == set(gone)
    assert [m for m in there if m][0] == sorted(gone)


def test_a_folder_without_git_has_nothing_to_note(tmp_path):
    p = Project.create(str(tmp_path / "one"), "one")
    p.delete_doc("not there.md")
    assert gitnotes.marks(p.path) is None and not os.path.exists(os.path.join(p.path, ".git"))


#: Every place in the app that deletes a file or takes its name away. Git's own modules are not
#: here (what they do there has tests of its own), nor is ``os.replace``: that writes a file.
#: A new one: if it can hit a file of a project, call ``projects.deleting`` before it, and give
#: it a way above.
PLACES = {
    # of a project, and noted
    "core/projects.py": {"remove": 6, "rename": 2, "rmtree": 1},    # (two are of the app itself)
    "core/recordstate.py": {"remove": 3, "rmtree": 2},      # (one: a layout; else its own notes)
    "procedures/loader.py": {"remove": 1, "rmtree": 1},     # (the folder is empty then)
    "ui/app.py": {"remove": 1},                             # clips
    "core/decisions.py": {"remove": 1},                     # a kept copy
    # what never was a file of a project: temporary ones, and the app's own
    "procedures/_files.py": {"remove": 1}, "ui/docwrite.py": {"remove": 1},
    "store/exportcheck.py": {"rmtree": 2, "rmdir": 1},      # *.tmp, which git does not take
    "bench.py": {"rmtree": 1}, "core/archive.py": {"remove": 1, "rmtree": 1},
    "core/errors.py": {"rename": 1}, "core/media.py": {"remove": 1},
    "core/videostore.py": {"remove": 2}, "extensions/manager.py": {"rmtree": 2},
    "net/backup.py": {"remove": 1}, "net/localapi.py": {"remove": 1},
    "ui/appcontrol.py": {"rmtree": 1},
}
GITS = {"core/projectgit.py", "core/gitput.py", "core/gitmerge.py", "core/gitnotes.py"}


def test_no_other_place_deletes_files():
    found, top = {}, os.path.dirname(ferrodac.__file__)
    for d, _dirs, names in os.walk(top):
        for path in (os.path.join(d, n) for n in names if n.endswith(".py")):
            rel = os.path.relpath(path, top).replace(os.sep, "/")
            with open(path, encoding="utf-8") as fh:
                calls = Counter(
                    n.func.attr for n in ast.walk(ast.parse(fh.read()))
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and (n.func.attr in ("rmtree", "unlink") or isinstance(n.func.value, ast.Name)
                         and (n.func.value.id, n.func.attr) in (
                             ("os", "remove"), ("os", "rename"), ("os", "renames"),
                             ("os", "rmdir"), ("os", "removedirs"), ("shutil", "move"))))
            if calls and rel not in GITS:
                found[rel] = dict(calls)
    assert found == PLACES
