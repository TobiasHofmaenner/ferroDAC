"""A setter of a project changes its own keys in the file as it is now, with the folder's
lock held. The copy in memory may be older than the last git sync, and what a merge or a
later version wrote into a file is not the setter's to drop."""

import json
import os
import threading

import pytest

from ferrodac.core import channelcolors
from ferrodac.core.projectlock import project_lock
from ferrodac.core.projects import (HubProject, Project, ProjectManager, put_layout,
                                    read_json)

ASKED = [{"at": ["name"], "ours": "Bakeout", "theirs": "Pump test"}]
WINDOWS = [{"name": "leak", "t0": 5.0, "t1": 6.0, "by": "Ada"},
           {"name": "bakeout", "t0": 1.0, "t1": 2.0}]
SPAN = {"t0": 1_700_000_000.0, "t1": None}


def _put(path, doc):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


@pytest.fixture
def pulled(tmp_path):
    """A project that is open, and what a colleague's commits have made of its files
    since: ``(p, the project.json that is there now)``."""
    p = HubProject.create(str(tmp_path / "p"), "Bakeout", "old words")
    p.set_meta(version=7, git_remote="https://hub.example/p.git")
    path = p.file_path("project.json")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    doc.update(name="Pump test", description="new words", span=SPAN, _conflicts=ASKED,
               version=3, git_remote="https://elsewhere.example/p.git", later={"a": 1},
               favorites={"windows": WINDOWS, "sources": []})
    _put(path, doc)
    return p, doc


SETTERS = [
    ("rename", lambda p: p.rename("Mine"), {"name": "Mine"}),
    ("set_meta", lambda p: p.set_meta(description="mine"), {"description": "mine"}),
    ("set_git_remote", lambda p: p.set_git_remote("https://u:secret@new.example/p.git"),
     {"git_remote": "https://new.example/p.git"}),
    ("set_span", lambda p: p.set_span(1.6e9, 1.65e9), {"span": {"t0": 1.6e9, "t1": 1.65e9}}),
    ("close_span", lambda p: p.close_span(1.75e9), {"span": {**SPAN, "t1": 1.75e9}}),
    ("add_window", lambda p: p.add_window("vent", 8, 9), {"favorites": {
        "windows": [*WINDOWS, {"name": "vent", "t0": 8.0, "t1": 9.0}], "sources": []}}),
    ("remove_window", lambda p: p.remove_window("bakeout"),
     {"favorites": {"windows": WINDOWS[:1], "sources": []}}),
    ("rename_window", lambda p: p.rename_window("leak", "leak 2"), {"favorites": {
        "windows": [{**WINDOWS[0], "name": "leak 2"}, WINDOWS[1]], "sources": []}}),
    ("bump", lambda p: p.bump(), {"version": 8}),
]


@pytest.mark.parametrize("change, own", [s[1:] for s in SETTERS], ids=[s[0] for s in SETTERS])
def test_a_setter_keeps_what_a_colleague_changed(pulled, change, own):
    p, there = pulled
    change(p)
    now = read_json(p.file_path("project.json"))
    assert now.pop("modified") != there.pop("modified")
    # the version and the remote are this machine's: never the ones a merge brought
    assert now == {**there, "version": 7, "git_remote": "https://hub.example/p.git", **own}
    assert p.name == now["name"] and p.to_record()["description"] == now["description"]


def test_a_setter_that_changes_nothing_writes_nothing(pulled):
    p, there = pulled
    assert not p.rename("  ") and not p.set_span("never") and not p.rename_window("x", "y")
    assert not p.rename_window("leak", "bakeout")
    assert read_json(p.file_path("project.json")) == there


def test_a_project_file_that_cannot_be_read_is_made_again_from_memory(pulled):
    p, _there = pulled
    for text in ("{broken", "[1]", json.dumps({"id": "another", "name": "Another"})):
        with open(p.file_path("project.json"), "w", encoding="utf-8") as fh:
            fh.write(text)
        p.set_meta(description=text)
        now = read_json(p.file_path("project.json"))
        assert (now["id"], now["name"], now["description"]) == (p.id, "Bakeout", text)


def test_a_record_leaves_what_it_does_not_carry_as_the_file_has_it(tmp_path):
    mgr = ProjectManager(str(tmp_path / "projects.json"), str(tmp_path / "hub"))
    rec = {"id": "p1", "name": "Bakeout", "version": 1, "sources": ["a/1", "b/2"]}
    p = mgr.apply_hub_record(rec)
    _put(p.file_path("project.json"), {**p.meta, "span": SPAN, "_conflicts": ASKED, "later": 1})
    _put(p.sources_path, {"sources": [{"key": "a/1", "label": "Ion"}], "_conflicts": ASKED})
    mgr.apply_hub_record({**rec, "version": 2, "name": "Bakeout 2"})
    now = read_json(p.file_path("project.json"))
    assert (now["name"], now["version"]) == ("Bakeout 2", 2)
    assert (now["span"], now["_conflicts"], now["later"]) == (SPAN, ASKED, 1)
    assert read_json(p.sources_path) == {
        "sources": [{"key": "a/1", "label": "Ion"}, {"key": "b/2"}], "_conflicts": ASKED}


def test_curated_channels_keep_the_rest_of_their_file(tmp_path):
    p = Project.create(str(tmp_path / "p"), "P")
    more = {"_conflicts": ASKED, "later": 1}
    _put(p.sources_path, {"sources": [{"key": "a/1", "label": "Ion"}, "b/2"], **more})
    p.set_sources([{"key": "c/3"}, {"key": "a/1"}, {"key": "b/2"}])
    assert read_json(p.sources_path) == {
        "sources": [{"key": "c/3"}, {"key": "a/1", "label": "Ion"}, {"key": "b/2"}], **more}
    p.curate(add=["d/4", "a/1"], remove={"c/3", "z/9"})
    assert read_json(p.sources_path) == {
        "sources": [{"key": "a/1", "label": "Ion"}, {"key": "b/2"}, {"key": "d/4"}], **more}
    assert p.source_keys() == {"a/1", "b/2", "d/4"}


def test_channel_names_keep_the_rest_of_their_file(tmp_path):
    p = Project.create(str(tmp_path / "p"), "P")
    later = {"b/2": {"text": "Ion", "lang": "de"}}
    _put(p.source_names_path, {"names": {"a/1": "Ion", **later}, "_conflicts": ASKED})
    assert p.set_source_name("a/1", " Pump ") == {"a/1": "Pump"}
    assert p.set_source_name("a/1", "") == {}
    assert read_json(p.source_names_path) == {"names": later, "_conflicts": ASKED}
    _put(p.source_names_path, {"names": {"a/1": "Ion"}, "_conflicts": ASKED})
    p.set_source_name("a/1", "")                          # the question is still there
    assert read_json(p.source_names_path) == {"names": {}, "_conflicts": ASKED}
    _put(p.source_names_path, {"names": {"a/1": "Ion"}})
    p.set_source_name("a/1", "")
    assert not os.path.exists(p.source_names_path)


@pytest.mark.parametrize("write, name", [
    (lambda p: p.set_source_name("b/2", "Pump"), "source_names.json"),
    (lambda p: p.set_sources([{"key": "b/2"}]), "sources.json"),
    (lambda p: p.curate(add=["b/2"]), "sources.json")])
def test_a_file_that_cannot_be_read_now_is_not_written_over(tmp_path, monkeypatch, write, name):
    """(Windows: an antivirus has it open.) The next edit finds it readable again."""
    import ferrodac.core.projects as projects
    p = Project.create(str(tmp_path / "p"), "P")
    _put(p.file_path(name), {"names": {"a/1": "Ion"}, "sources": [{"key": "a/1"}]})
    before = open(p.file_path(name), "rb").read()

    def refuse(path, mode="r", **kw):
        if "r" in mode and str(path).endswith(name):
            raise PermissionError(13, "held", path)
        return open(path, mode, **kw)
    monkeypatch.setattr(projects, "open", refuse, raising=False)
    write(p)
    monkeypatch.undo()
    assert open(p.file_path(name), "rb").read() == before


# -- the lock --------------------------------------------------------------------------
def _record(p):
    p.manager.apply_hub_record({**p.to_record(), "version": 90, "layouts": {"New": "{}"}})


WRITERS = {
    **{name: change for name, change, _own in SETTERS},
    "set_sources": lambda p: p.set_sources([{"key": "z/9"}]),
    "curate": lambda p: p.curate(add=["z/9"]),
    "set_source_name": lambda p: p.set_source_name("a/1", "Pump"),
    "colours": lambda p: channelcolors.write(p.path, {"a/1": "#010203"}),
    "colours merged": lambda p: channelcolors.replace_entries(p.path, {"a/1": "#010203"}),
    "put_layout": lambda p: put_layout(p.layout_path("Main"), b"{}"),
    "delete_layout": lambda p: p.delete_layout("Main"),
    "rename_layout": lambda p: p.rename_layout("Main", "Zwei"),
    "duplicate_layout": lambda p: p.duplicate_layout("Main"),
    "a record": _record,
    "a leaked token": lambda p: Project(p.path),
}


@pytest.mark.parametrize("write", WRITERS.values(), ids=WRITERS)
def test_every_writer_waits_for_who_has_the_folder(tmp_path, monkeypatch, write):
    """Somebody who holds the lock finds the files unchanged until he lets go. What he
    wrote himself is there afterwards: the writer reads only then."""
    from ferrodac.core import projectlock
    monkeypatch.setattr(projectlock.ProjectLock, "PATIENCE", 20)
    mgr = ProjectManager(str(tmp_path / "projects.json"), str(tmp_path / "hub"))
    p = mgr.apply_hub_record({"id": "p1", "name": "P", "version": 1, "layouts": {"Main": "{ }"},
                              "windows": WINDOWS, "span_t0": SPAN["t0"]})
    p.manager = mgr

    def files():
        return {os.path.join(at, n): open(os.path.join(at, n), "rb").read()
                for at, _dirs, names in os.walk(p.path) for n in names}

    with project_lock(p.path).hold("a test"):
        meta = read_json(p.file_path("project.json"))
        if write is WRITERS["a leaked token"]:
            meta["git_remote"] = "https://u:secret@hub.example/p.git"
            _put(p.file_path("project.json"), meta)
        t = threading.Thread(target=write, args=(p,))
        t.start()
        t.join(0.05)
        _put(p.file_path("project.json"), {**meta, "later": 1})
        before = files()
        t.join(0.05)
        assert t.is_alive() and files() == before
    t.join(20)
    assert not t.is_alive() and files() != before
    assert read_json(p.file_path("project.json"))["later"] == 1
