"""Regression tests for the Project model + registry (ferrodac.core.projects)."""

import json
import os
import shutil
import tempfile
import time

import pytest

from ferrodac.core.projects import (
    HubProject,
    Project,
    ProjectManager,
    is_project,
    span_text,
)


def test_create_and_layout_scan():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1", "a description")
    assert is_project(p.path) and p.id and p.name == "Experiment 1"
    # project.json holds META only; the subfolders exist
    meta = json.load(open(os.path.join(p.path, "project.json")))
    assert meta["name"] == "Experiment 1" and "id" in meta and "layouts" not in meta
    for sub in ("layouts", "docs", "reports"):
        assert os.path.isdir(os.path.join(p.path, sub))

    # the folder IS the list — drop a layout file, it shows up on scan
    assert p.layouts() == []
    open(p.layout_path("overview"), "w").write("{}")
    assert p.layouts() == ["overview"]
    # parsed for the Explorer: panel count (0 here / unparseable → 0)
    assert p.layout_panels("overview") == 0
    json.dump({"layout": {"panels": [{"id": "a"}, {"id": "b"}]}},
              open(p.layout_path("rich"), "w"))
    assert p.layout_panels("rich") == 2


def test_curated_sources_round_trip():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1")
    assert p.sources() == [] and p.source_keys() == set()    # nothing curated yet
    p.set_sources([{"key": "dev/p1"}, {"key": "dev/temp"}])
    assert p.source_keys() == {"dev/p1", "dev/temp"}         # the lens selection
    # persists to sources.json (NOT into project.json — meta stays clean)
    assert json.load(open(os.path.join(p.path, "sources.json")))["sources"][0]["key"] == "dev/p1"
    assert "sources" not in json.load(open(os.path.join(p.path, "project.json")))
    # a fresh handle re-reads the selection from disk
    assert Project(p.path).source_keys() == {"dev/p1", "dev/temp"}


def test_source_names_round_trip():
    """A project's channel display names: their own file (source_names.json), a
    relabel keyed by source key, blank = back to the device's name, the file goes
    with the last name, and a hub echo (apply_record) leaves them alone."""
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1")
    assert p.source_names() == {} and not os.path.exists(p.source_names_path)
    assert p.set_source_name("dev/p1", " Chamber pressure ") == {"dev/p1": "Chamber pressure"}
    p.set_source_name("dev/t", "Bake-out")
    assert Project(p.path).source_names() == {"dev/p1": "Chamber pressure",
                                              "dev/t": "Bake-out"}
    assert "names" not in json.load(open(os.path.join(p.path, "project.json")))
    p.set_source_name("dev/p1", "")                       # blank = the device's name again
    assert p.source_names() == {"dev/t": "Bake-out"}
    p.set_source_name("dev/t", None)
    assert p.source_names() == {} and not os.path.exists(p.source_names_path)
    p.set_source_name("dev/t", "Bake-out")
    p.apply_record({"id": p.id, "name": "Experiment 1", "sources": ["dev/t"]})
    assert p.source_names() == {"dev/t": "Bake-out"} and p.source_keys() == {"dev/t"}
    with open(p.source_names_path, "w", encoding="utf-8") as fh:
        fh.write('{"names": {"dev/t": 3, "dev/u": " ", "dev/v": "ok"}}')
    assert p.source_names() == {"dev/v": "ok"}            # only real names survive a bad file


def test_docs_scan():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1")
    assert p.docs() == []                                    # nothing dropped yet
    open(os.path.join(p.docs_dir, "protocol.md"), "w").write("# notes")
    open(os.path.join(p.docs_dir, "datasheet.pdf"), "w").write("%PDF")
    os.makedirs(os.path.join(p.docs_dir, "subdir"))         # dirs are ignored
    docs = p.docs()
    assert [x["name"] for x in docs] == ["datasheet.pdf", "protocol.md"]   # sorted, files only
    assert {x["ext"] for x in docs} == {"pdf", "md"}


def test_saved_windows_round_trip():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1")
    assert p.windows() == []
    p.add_window("bakeout", 1000.0, 1600.0)
    p.add_window("pumpdown", 2000.0, 2300.0)
    assert [w["name"] for w in p.windows()] == ["bakeout", "pumpdown"]
    # same name replaces (no dupes); persists to project.json meta
    p.add_window("bakeout", 1100.0, 1700.0)
    assert len(p.windows()) == 2
    assert next(w for w in p.windows() if w["name"] == "bakeout")["t0"] == 1100.0
    assert Project(p.path).windows() == p.windows()         # reloads from disk
    p.remove_window("bakeout")
    assert [w["name"] for w in p.windows()] == ["pumpdown"]


def test_recordings_scan_and_parse():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "exp1"), "Experiment 1")
    assert p.recordings() == []                              # nothing recorded yet

    def _run(name, t0, t1, nsrc, exported, ntags=0):
        run = os.path.join(p.reports_dir, name)
        os.makedirs(run)
        man = {"t0": t0, "t1": t1, "exported_at": exported,
               "sources": [{"key": f"s{i}"} for i in range(nsrc)]}
        if ntags:
            man["tags"] = ntags
        json.dump(man, open(os.path.join(run, "manifest.json"), "w"))

    _run("run_A", 1000.0, 1060.0, 3, "2026-06-19T10:00:00Z", ntags=2)
    _run("run_B", 2000.0, 2030.0, 1, "2026-06-19T12:00:00Z")
    os.makedirs(os.path.join(p.reports_dir, "not_a_run"))   # no manifest → ignored
    recs = p.recordings()
    assert [r["name"] for r in recs] == ["run_B", "run_A"]   # newest (exported_at) first
    a = next(r for r in recs if r["name"] == "run_A")
    assert a["sources"] == 3 and a["tags"] == 2 and a["t1"] - a["t0"] == 60.0


def test_registry_track_create_adopt_and_active():
    d = tempfile.mkdtemp()
    reg = os.path.join(d, "projects.json")
    mgr = ProjectManager(reg)
    assert mgr.projects() == []

    # ensure_default creates a built-in Default + registers it as active
    default = mgr.ensure_default(default_dir=os.path.join(d, "default_proj"))
    assert default.name == "Default" and mgr.active.id == default.id
    assert os.path.exists(reg)

    # track a NEW folder (create there) and an EXISTING project folder (adopt)
    p1 = mgr.track(os.path.join(d, "exp1"), "Experiment 1")
    existing = Project.create(os.path.join(d, "elsewhere"), "Adopted")
    p2 = mgr.track(existing.path)                 # adopt — same id, no name needed
    assert p2.id == existing.id and p2.name == "Adopted"
    assert {p.name for p in mgr.projects()} == {"Default", "Experiment 1", "Adopted"}

    # active persists in the registry; a fresh manager reloads paths + active
    mgr.set_active(p1.id)
    mgr2 = ProjectManager(reg)
    assert {p.name for p in mgr2.projects()} == {"Default", "Experiment 1", "Adopted"}
    assert mgr2.active.id == p1.id


def test_legacy_root_migration():
    d = tempfile.mkdtemp()
    legacy = os.path.join(d, "legacy")
    Project.create(os.path.join(legacy, "old1"), "Old 1")
    Project.create(os.path.join(legacy, "old2"), "Old 2")
    mgr = ProjectManager(os.path.join(d, "projects.json"))
    mgr.ensure_default(default_dir=os.path.join(d, "def"), legacy_root=legacy)
    # adopts the projects already in the legacy root instead of making a Default
    assert {p.name for p in mgr.projects()} == {"Old 1", "Old 2"}


@pytest.mark.parametrize("text", ["[1, 2]", "null", "7", '"x"', "{", ""])
def test_a_project_json_that_is_none_does_not_stop_the_start(tmp_path, text):
    """One damaged file in a cached hub project or in a folder of the list: that project
    is left out, and the others open. A list or a number used to end the start of the app."""
    good = Project.create(str(tmp_path / "good"), "Good")
    for bad in ("hub_cache/abc", "projects/x"):
        (tmp_path / bad).mkdir(parents=True)
        (tmp_path / bad / "project.json").write_text(text, encoding="utf-8")
    reg = tmp_path / "projects.json"
    reg.write_text(json.dumps({"projects": [str(tmp_path / "projects" / "x"), good.path],
                               "active": good.id}), encoding="utf-8")
    mgr = ProjectManager(str(reg))
    assert [p.name for p in mgr.projects()] == ["Good"] and mgr.active.id == good.id
    assert (tmp_path / "hub_cache/abc/project.json").read_text(encoding="utf-8") == text


def test_missing_folder_is_dropped():
    d = tempfile.mkdtemp()
    reg = os.path.join(d, "projects.json")
    p = ProjectManager(reg).track(os.path.join(d, "p1"), "P1")
    shutil.rmtree(p.path)                          # folder removed out from under us
    assert ProjectManager(reg).projects() == []    # reload silently drops it


# -- hub projects (client side: synced records cached as mountable folders) --
def _rec(pid, name, version=1, sources=None, windows=None, deleted=False):
    return {"id": pid, "name": name, "version": version, "deleted": deleted,
            "sources": sources or [], "windows": windows or [], "layouts": {}}


def test_apply_hub_record_materialises_mountable_cache():
    d = tempfile.mkdtemp()
    mgr = ProjectManager(os.path.join(d, "projects.json"),
                         hub_cache_dir=os.path.join(d, "hub_cache"))
    p = mgr.apply_hub_record(_rec("h1", "Shared exp", sources=["mg/ch1"],
                                  windows=[{"name": "bk", "t0": 1.0, "t1": 2.0}]))
    assert isinstance(p, HubProject) and p.is_hub is True
    assert mgr.get("h1") is p and p in mgr.projects()      # merged with local
    # the cache is a REAL project folder (mountable / openable as local)
    assert is_project(p.path) and Project(p.path).source_keys() == {"mg/ch1"}
    assert [w["name"] for w in p.windows()] == ["bk"]


def test_apply_hub_record_lww():
    d = tempfile.mkdtemp()
    mgr = ProjectManager(os.path.join(d, "projects.json"))
    mgr.apply_hub_record(_rec("h1", "v1", version=1))
    mgr.apply_hub_record(_rec("h1", "v3", version=3))         # newer wins
    mgr.apply_hub_record(_rec("h1", "stale", version=2))      # older ignored
    assert mgr.get("h1").name == "v3"


def test_apply_hub_record_ignores_unsafe_id(tmp_path):
    """A hub record's id is a wire value: one that would leave the hub cache (or name
    a path at all) is ignored — never rendered to disk, never tracked (HY-1)."""
    cache = tmp_path / "base" / "hub_cache"
    cache.mkdir(parents=True)
    mgr = ProjectManager(str(tmp_path / "base" / "projects.json"), hub_cache_dir=str(cache))
    for bad in ("../evil", "../../evil2", str(tmp_path / "abs"), "a/b", "..", "-x"):
        assert mgr.apply_hub_record(_rec(bad, "x")) is None, bad
        assert mgr.get(bad) is None
    assert os.listdir(tmp_path) == ["base"]                     # nothing escaped the cache
    assert os.listdir(tmp_path / "base") == ["hub_cache"]
    assert os.listdir(cache) == []                              # nor landed inside it
    assert mgr.projects() == []
    good = mgr.apply_hub_record(_rec("h1", "ok"))               # a valid id still materialises
    assert isinstance(good, HubProject) and is_project(good.path)
    assert os.path.commonpath([os.path.realpath(str(cache)), good.path]) == \
        os.path.realpath(str(cache))


def test_hub_active_id_survives_cold_start_and_is_restorable():
    """A hub project active at quit isn't in the local registry at a cold start (it syncs only
    after the hub connects). Its id is REMEMBERED (pending_active) and kept in the registry —
    not overwritten by the local display fallback — so the app can land on it once it arrives."""
    d = tempfile.mkdtemp()
    reg = os.path.join(d, "projects.json")
    with open(reg, "w") as fh:
        json.dump({"projects": [], "active": "h1"}, fh)       # a hub project was active at quit
    mgr = ProjectManager(reg, hub_cache_dir=os.path.join(d, "cache"))
    mgr.ensure_default(default_dir=os.path.join(d, "def"))    # cold start: h1 not synced yet
    # h1 is remembered as pending; a local Default is only the DISPLAY fallback
    assert mgr.pending_active == "h1"
    assert mgr.active is not None and mgr.active.id != "h1"
    with open(reg) as fh:                                     # …registry still names h1 active
        assert json.load(fh)["active"] == "h1"
    # the hub delivers h1 → landing on it clears the pending marker + persists h1
    mgr.apply_hub_record(_rec("h1", "Shared", version=1))
    assert mgr.get("h1") is not None
    assert mgr.set_active("h1") is True
    assert mgr.pending_active == ""
    with open(reg) as fh:
        assert json.load(fh)["active"] == "h1"


def test_local_active_project_is_unaffected_by_pending_logic():
    """The common local case is untouched: a local active project has no pending marker and
    the registry persists it (not a phantom)."""
    d = tempfile.mkdtemp()
    reg = os.path.join(d, "projects.json")
    mgr = ProjectManager(reg)
    default = mgr.ensure_default(default_dir=os.path.join(d, "def"))
    assert mgr.pending_active == "" and mgr.active.id == default.id
    with open(reg) as fh:
        assert json.load(fh)["active"] == default.id
    # a tombstone drops it
    assert mgr.apply_hub_record(_rec("h1", "", version=4, deleted=True)) is None
    assert mgr.get("h1") is None


def test_dropping_the_active_hub_project_is_handed_to_the_app_and_persisted():
    """A tombstone for the ACTIVE hub project: it leaves the workspace, the app is
    handed it once (to save its session and land elsewhere), and the registry no
    longer names it active (a restart does not land on a deleted project)."""
    d = tempfile.mkdtemp()
    reg = os.path.join(d, "projects.json")
    mgr = ProjectManager(reg, hub_cache_dir=os.path.join(d, "cache"))
    mgr.track(os.path.join(d, "loc"), "Local")
    hp = mgr.apply_hub_record(_rec("h1", "Hub one"))
    mgr.set_active("h1")
    assert mgr.active.id == "h1"
    mgr.apply_hub_record(_rec("h1", "", version=2, deleted=True))
    assert mgr.get("h1") is None and mgr.active is None
    assert mgr.take_gone_active() is hp and mgr.take_gone_active() is None
    with open(reg) as fh:
        assert json.load(fh)["active"] == ""
    assert os.path.isfile(os.path.join(hp.path, "project.json"))   # the folder stays


def test_hubproject_bump_and_share_to_hub():
    d = tempfile.mkdtemp()
    mgr = ProjectManager(os.path.join(d, "projects.json"))
    h = mgr.apply_hub_record(_rec("h1", "Exp", version=2))
    h.set_sources([{"key": "a/b"}])
    rec = h.bump()                                   # a local edit → publish this
    assert rec["version"] == 3 and rec["sources"] == ["a/b"]
    # promote a local project: share_to_hub yields its record (same id)
    local = mgr.track(os.path.join(d, "loc"), "Local")
    local.add_window("w", 1.0, 5.0)
    shared = mgr.share_to_hub(local.id)
    assert shared["id"] == local.id and shared["windows"][0]["name"] == "w"


def test_record_carries_git_remote():
    """The shared repo URL travels in the project record (§8.2 — the hub indexes it)."""
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "p"), "P")
    p.set_git_remote("https://example/repo.git")
    rec = p.to_record()
    assert rec["git_remote"] == "https://example/repo.git"
    q = Project(os.path.join(d, "q"))
    q.apply_record(rec)
    assert q.git_remote == "https://example/repo.git"


def test_git_remote_is_stored_credential_free():
    """set_git_remote strips any embedded token — a secret must never reach
    project.json (which is fanned to clients, backed up, and zipped)."""
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "p"), "P")
    p.set_git_remote("https://ferrodac:SECRET@git/o/repo.git")
    assert p.git_remote == "https://git/o/repo.git"
    assert "SECRET" not in json.dumps(p.meta)


def test_load_scrubs_a_pre_fix_tokened_project_json():
    """A project.json written before the leak fix (token embedded in git_remote) is
    self-healed on load: stripped in memory AND rewritten to disk."""
    d = tempfile.mkdtemp()
    path = os.path.join(d, "proj")
    os.makedirs(path)
    with open(os.path.join(path, "project.json"), "w", encoding="utf-8") as fh:
        json.dump({"id": "P", "name": "P",
                   "git_remote": "https://ferrodac:LEAKED@git/o/P.git"}, fh)
    p = Project(path)                                       # _load scrubs on read
    assert p.git_remote == "https://git/o/P.git"
    with open(os.path.join(path, "project.json"), encoding="utf-8") as fh:
        on_disk = json.load(fh)
    assert on_disk["git_remote"] == "https://git/o/P.git"  # file rewritten
    assert "LEAKED" not in json.dumps(on_disk)


def test_projects_dedup_local_working_copy_over_hub_cache():
    """A LOCAL checkout (same id) hides the hub CACHE entry — your clone is the copy."""
    d = tempfile.mkdtemp()
    mgr = ProjectManager(os.path.join(d, "registry.json"),
                         hub_cache_dir=os.path.join(d, "hub"))
    rec = {"id": "X", "name": "Shared", "version": 1, "sources": [], "windows": [],
           "layouts": {}, "deleted": False, "git_remote": "u"}
    mgr.apply_hub_record(rec)
    assert len(mgr.projects()) == 1 and mgr.projects()[0].is_hub
    # materialise a LOCAL folder with the same id (what a clone would have) + track it
    local = Project(os.path.join(d, "clone"))
    local.apply_record(rec)
    mgr.track(os.path.join(d, "clone"))
    projs = mgr.projects()
    assert len(projs) == 1 and projs[0].is_hub is False     # local working copy wins
    assert mgr.get("X").is_hub is False


def test_is_on_hub_recognises_local_working_copy():
    """A LOCAL clone of a shared project is still 'on the hub' (collab-eligible),
    even though is_hub is False after the dedup."""
    d = tempfile.mkdtemp()
    mgr = ProjectManager(os.path.join(d, "reg.json"), hub_cache_dir=os.path.join(d, "hub"))
    rec = {"id": "X", "name": "S", "version": 1, "sources": [], "windows": [],
           "layouts": {}, "deleted": False}
    mgr.apply_hub_record(rec)
    assert mgr.is_on_hub("X")
    local = Project(os.path.join(d, "clone"))
    local.apply_record(rec)
    mgr.track(os.path.join(d, "clone"))               # working copy (same id)
    assert mgr.get("X").is_hub is False               # local copy wins the dedup
    assert mgr.is_on_hub("X")                          # …but it's still shared on the hub
    assert not mgr.is_on_hub("nope")


def test_layout_edit_ops():
    import os
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "e"), "E")
    open(p.layout_path("overview"), "w").write("{}")
    # rename
    assert p.rename_layout("overview", "main") is True
    assert p.layouts() == ["main"]
    # duplicate → a fresh copy appears (name is _safe-encoded by layout_path)
    dup = p.duplicate_layout("main")
    assert dup is not None and len(p.layouts()) == 2 and "main" in p.layouts()
    # delete it again
    p.delete_layout(dup)
    assert p.layouts() == ["main"]
    # rename refuses a clash / empty
    open(p.layout_path("other"), "w").write("{}")
    assert p.rename_layout("main", "other") is False and p.rename_layout("main", "") is False


def test_doc_and_recording_and_bookmark_edit_ops():
    import os
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "e"), "E")
    open(os.path.join(p.docs_dir, "a.txt"), "w").write("x")
    assert p.rename_doc("a.txt", "b.txt") is True
    assert [x["name"] for x in p.docs()] == ["b.txt"]
    p.delete_doc("b.txt")
    assert p.docs() == []
    # a recording folder is removed only within reports/
    run = os.path.join(p.reports_dir, "run_1")
    os.makedirs(run)
    p.delete_recording(run)
    assert not os.path.exists(run)
    outside = os.path.join(d, "keep")                # a dir OUTSIDE reports/ (cross-platform)
    os.makedirs(outside)
    p.delete_recording(outside)                      # outside reports/ → no-op (safety)
    assert os.path.isdir(outside)
    # bookmark rename
    p.add_window("win", 1.0, 2.0)
    assert p.rename_window("win", "bakeout") is True
    assert [w["name"] for w in p.windows()] == ["bakeout"]


def test_project_rename():
    import os
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "e"), "Old")
    assert p.rename("New") is True and p.name == "New"
    assert Project(p.path).name == "New"             # persisted
    assert p.rename("  ") is False                    # empty rejected


def test_doc_room_relpath_maps_project_docs(tmp_path):
    """Each project doc gets its OWN collaboration room id (HY-9): the root README
    keeps the historic 'README.md' room; docs/ files map to their docs/-relative
    path. Anything that would collide with the README room, or isn't a project
    text doc, gets no room (None)."""
    p = Project.create(str(tmp_path / "exp"), "Exp")
    other = Project.create(str(tmp_path / "other"), "Other")
    readme = p.ensure_readme()
    notes = os.path.join(p.docs_dir, "notes.md")
    open(notes, "w").write("# notes")
    os.makedirs(os.path.join(p.docs_dir, "sub"))
    nested = os.path.join(p.docs_dir, "sub", "x.md")
    open(nested, "w").write("x")

    assert p.doc_room_relpath(readme) == "README.md"          # the existing room id
    assert p.doc_room_relpath(notes) == "notes.md"
    assert p.doc_room_relpath(nested) == "sub/x.md"           # '/' separators
    assert p.doc_room_relpath(os.path.join(p.docs_dir, "plan.markdown")) == "plan.markdown"
    assert p.doc_room_relpath(os.path.join(p.docs_dir, "log.txt")) == "log.txt"
    # docs/README.md would share the root README's room (the hub maps README.md
    # under docs/) — it must not get one
    assert p.doc_room_relpath(os.path.join(p.docs_dir, "README.md")) is None
    assert p.doc_room_relpath(os.path.join(p.docs_dir, "readme.md")) is None
    # names the hub refuses (dot segments) get no room either
    assert p.doc_room_relpath(os.path.join(p.docs_dir, ".hidden.md")) is None
    assert p.doc_room_relpath(os.path.join(p.docs_dir, ".git", "x.md")) is None
    # another project's doc, a file outside any project, a sibling folder that only
    # shares the "docs" prefix, and a non-text doc → no room
    other_notes = os.path.join(other.docs_dir, "notes.md")
    open(other_notes, "w").write("theirs")
    assert p.doc_room_relpath(other_notes) is None
    assert p.doc_room_relpath(other.ensure_readme()) is None
    assert p.doc_room_relpath(os.path.join(tempfile.gettempdir(), "x.md")) is None
    assert p.doc_room_relpath(os.path.join(p.path, "docs2", "x.md")) is None
    assert p.doc_room_relpath(os.path.join(p.path, "notes.md")) is None   # root, not docs/
    assert p.doc_room_relpath(os.path.join(p.docs_dir, "data.csv")) is None
    assert p.doc_room_relpath(p.docs_dir) is None
    assert p.doc_room_relpath("") is None and p.doc_room_relpath(None) is None


# -- the campaign span (DESIGN §8.3) -------------------------------------------
_E = 1_700_000_000.0                     # a campaign-span time (2023-11-14)
E1000, E1500, E2000, E2500, E3000 = (_E + k for k in (1000, 1500, 2000, 2500, 3000))


def _bare_project(path, pid):
    """A project.json from before the span field (no 'span' key at all)."""
    os.makedirs(path)
    with open(os.path.join(path, "project.json"), "w", encoding="utf-8") as fh:
        json.dump({"ferrodac_project": 1, "id": pid, "name": pid}, fh)
    return Project(path)


def test_campaign_span_opens_at_creation_and_edits():
    d = tempfile.mkdtemp()
    before = time.time()
    p = Project.create(os.path.join(d, "exp"), "Exp")
    t0, t1 = p.span
    assert t0 is not None and before - 1 <= t0 <= time.time() + 1 and t1 is None
    assert p.span_text.startswith("since ")
    assert p.set_span(E1000, E2000) and p.span == (E1000, E2000)
    assert Project(p.path).span == (E1000, E2000)                    # persisted
    assert p.set_span(E3000, E2500) and p.span == (E2500, E3000)   # reversed → swapped
    assert p.set_span(E1000) and p.span == (E1000, None)             # reopened
    assert p.close_span(E1500) and p.span == (E1000, E1500)
    assert not p.set_span(None) and not p.set_span("x") and not p.set_span(0)
    assert p.span == (E1000, E1500)                                  # refused → unchanged
    q = _bare_project(os.path.join(d, "old"), "old")                   # pre-field project
    assert q.span == (None, None) and q.span_text == "" and not q.close_span()


def test_span_text_forms():
    day = 86400.0
    t0 = time.mktime((2026, 3, 3, 9, 12, 0, 0, 0, -1))                  # local time
    assert span_text(None, None) == "" and span_text(0, 0) == ""
    assert span_text(t0, None) == "since 3 Mar 2026"
    assert span_text(t0, t0 + 3600) == "3 Mar 2026, 09:12–10:12"
    assert span_text(t0, t0 + 30 * day) == "3 Mar – 2 Apr 2026"
    assert span_text(t0, t0 + 400 * day) == "3 Mar 2026 – 7 Apr 2027"
    assert span_text(t0 + 30 * day, t0) == "3 Mar – 2 Apr 2026"        # reversed pair


def test_record_carries_span_and_an_old_record_keeps_it():
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "p"), "P")
    p.set_span(E1000, E2000)
    rec = p.to_record()
    assert (rec["span_t0"], rec["span_t1"]) == (E1000, E2000)
    q = Project(os.path.join(d, "q"))
    q.apply_record(rec)
    assert q.span == (E1000, E2000)
    p.set_span(E1000)                           # open: t1 travels as 0, lands as None
    q.apply_record(p.to_record())
    assert q.span == (E1000, None)
    # a record from before the field (an older hub echoing the project) leaves it alone
    q.apply_record({k: v for k, v in p.to_record().items() if not k.startswith("span_")})
    assert q.span == (E1000, None)
    r = _bare_project(os.path.join(d, "r"), "r")  # never set → 0/0 on the wire, sets nothing
    assert (r.to_record()["span_t0"], r.to_record()["span_t1"]) == (0.0, 0.0)
    q.apply_record(r.to_record())
    assert q.span == (E1000, None)
    swapped = dict(rec, span_t0=E2000, span_t1=E1000)   # a reversed wire pair is swapped
    q.apply_record(swapped)
    assert q.span == (E1000, E2000)


# a value that is not an epoch time in seconds: inf, NaN, 1e20, a millisecond stamp,
# before 1973 / after the year 3000 (the Windows localtime limit), not a number
_NOT_TIMES = [float("inf"), float("nan"), "inf", 1e20, 1_733_000_000_000.0, 5e7,
              32503680001.0, -1e9, "soon", True, [1]]


@pytest.mark.parametrize("bad", _NOT_TIMES)
def test_span_values_outside_the_sane_range_are_refused(bad):
    from ferrodac.core.projects import span_time
    assert span_time(bad) is None
    assert span_time(E1000) == E1000 and span_time(str(E1000)) == E1000
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "p"), "P")
    assert p.set_span(E1000, E2000)
    assert not p.set_span(bad) and not p.set_span(E1000, bad)
    assert p.span == (E1000, E2000) and Project(p.path).span == (E1000, E2000)
    q = Project(os.path.join(d, "q"))                   # a hub record: ignored, not stored
    q.apply_record(p.to_record())
    q.apply_record(dict(p.to_record(), span_t0=bad))
    q.apply_record(dict(p.to_record(), span_t1=bad))
    assert q.span == (E1000, E2000)


@pytest.mark.parametrize("t0,t1", [(float("inf"), None), (1e20, None),
                                   (1_733_000_000_000.0, None), (E1000, 1e20),
                                   ("junk", None)])
def test_a_bad_stored_span_reads_as_unset_and_never_raises(t0, t1):
    """A project.json written before the check (or by hand) heals itself: the
    reader maps a value that is not a time to None, and span_text never raises,
    so the title, the navigator and the project dict still render."""
    d = tempfile.mkdtemp()
    p = Project.create(os.path.join(d, "p"), "P")
    p.meta["span"] = {"t0": t0, "t1": t1}
    p.save()
    q = Project(p.path)
    if t0 == E1000:
        assert q.span == (E1000, None)                   # a bad end reads as open
        assert q.span_text.startswith("since ")
    else:
        assert q.span == (None, None) and q.span_text == ""
    assert q.to_record()["span_t0"] in (0.0, E1000)
    for a, b in ((t0, t1), (1e300, 1e300), (E1000, float("inf")), (-1e300, None)):
        assert isinstance(span_text(a, b), str)


# -- hub projects stay usable offline (DESIGN §20.1) ---------------------------
def test_hub_cache_is_listed_offline_at_startup(tmp_path):
    """A hub project cached here is a complete local copy: a restart lists it (and
    lands on it when it was active) with no hub — offline (not live) until the hub
    delivers it again. An OLDER hub version then keeps our offline edits."""
    reg = str(tmp_path / "projects.json")
    cache = str(tmp_path / "hub_cache")
    mgr = ProjectManager(reg, hub_cache_dir=cache)
    mgr.ensure_default(default_dir=str(tmp_path / "def"))
    hp = mgr.apply_hub_record(_rec("h1", "Shared", version=3, sources=["a/b"]))
    assert mgr.set_active("h1") and mgr.is_on_hub("h1")
    hp.rename("Edited offline")
    hp.bump()                                            # v4 — never reached the hub

    mgr2 = ProjectManager(reg, hub_cache_dir=cache)      # restart, no hub
    mgr2.ensure_default(default_dir=str(tmp_path / "def"))
    h = mgr2.get("h1")
    assert isinstance(h, HubProject) and h.is_hub and h in mgr2.projects()
    assert mgr2.active is h and mgr2.pending_active == ""
    assert h.name == "Edited offline" and h.version == 4
    assert h.source_keys() == {"a/b"}
    assert not mgr2.is_on_hub("h1")                    # offline: not listed (yet)
    # the hub connects and sends its (older) copy: ours is kept, and it is live now
    assert mgr2.apply_hub_record(_rec("h1", "Shared", version=3)) is h
    assert h.name == "Edited offline" and h.version == 4
    assert mgr2.is_on_hub("h1")


def test_hub_cache_adoption_skips_foreign_folders_and_writes_nothing(tmp_path):
    """Only a real cache entry is adopted: its folder name is a safe id that its
    project.json carries, inside the cache. Adopting reads; it writes nothing."""
    cache = tmp_path / "hub_cache"
    good = Project(str(cache / "h1"))
    good.apply_record(_rec("h1", "Good", version=2))
    Project(str(cache / "other")).apply_record(_rec("not-other", "Mismatch"))
    Project(str(cache / "bad name")).apply_record(_rec("bad name", "Unsafe"))
    outside = Project(str(tmp_path / "outside"))
    outside.apply_record(_rec("linked", "Outside"))
    os.symlink(outside.path, str(cache / "linked"))
    (cache / "empty").mkdir()
    (cache / "stray.txt").write_text("x", encoding="utf-8")
    meta = cache / "h1" / "project.json"
    before = (meta.read_bytes(), meta.stat().st_mtime_ns)
    mgr = ProjectManager(str(tmp_path / "projects.json"), hub_cache_dir=str(cache))
    assert [p.id for p in mgr.projects()] == ["h1"]
    assert (meta.read_bytes(), meta.stat().st_mtime_ns) == before


def test_hub_offline_keeps_hub_projects_usable(tmp_path):
    """Disconnect marks hub projects offline instead of forgetting them: still
    listed, still active, editable; the hub listing them again makes them live."""
    mgr = ProjectManager(str(tmp_path / "projects.json"),
                         hub_cache_dir=str(tmp_path / "hub_cache"))
    local = mgr.track(str(tmp_path / "loc"), "Local")
    mgr.apply_hub_record(_rec("h1", "Hub one"))
    mgr.set_active("h1")
    mgr.set_hub_offline()
    assert mgr.get("h1") is not None and mgr.active.id == "h1"
    assert {p.id for p in mgr.projects()} == {local.id, "h1"}
    assert not mgr.is_on_hub("h1")
    assert mgr.active.bump()["version"] == 2            # an offline edit
    mgr.apply_hub_record(_rec("h1", "Hub one", version=1))
    assert mgr.is_on_hub("h1") and mgr.get("h1").version == 2
    mgr.apply_hub_record(_rec("h1", "", version=5, deleted=True))
    assert not mgr.is_on_hub("h1") and mgr.get("h1") is None


def test_shared_only_project_is_not_shadowed_by_its_old_folder_after_restart(tmp_path):
    """Sharing the ONLY local project untracks it (its folder stays as a backup).
    At the next start the Default/legacy adoption must not take that folder back
    as a LOCAL project of the same id: it would hide the hub copy, and the user
    would edit the stale pre-share folder. The hub copy is listed (offline) and
    stays the active project."""
    reg = str(tmp_path / "projects.json")
    cache = str(tmp_path / "hub_cache")
    legacy = str(tmp_path / "projects")
    default_dir = os.path.join(legacy, "Default")
    mgr = ProjectManager(reg, hub_cache_dir=cache)
    local = mgr.ensure_default(default_dir=default_dir, legacy_root=legacy)
    pid = local.id
    hp = mgr.apply_hub_record(mgr.share_to_hub(pid))     # what _share_project does
    mgr.untrack(pid)
    mgr.set_active(pid)
    hp.rename("Worked on after sharing")
    hp.bump()

    mgr2 = ProjectManager(reg, hub_cache_dir=cache)      # restart, hub not connected
    active = mgr2.ensure_default(default_dir=default_dir, legacy_root=legacy)
    assert active is mgr2.get(pid) and active.is_hub
    assert active.name == "Worked on after sharing"
    assert [p.id for p in mgr2.projects()] == [pid]       # the hub copy, once
    with open(reg, encoding="utf-8") as fh:
        assert json.load(fh) == {"projects": [], "active": pid}
    # an unrelated local project in the legacy root is still adopted
    Project.create(os.path.join(legacy, "Other"), "Other")
    mgr3 = ProjectManager(reg, hub_cache_dir=cache)
    mgr3.ensure_default(default_dir=default_dir, legacy_root=legacy)
    assert {p.name for p in mgr3.projects()} == {"Worked on after sharing", "Other"}
    assert mgr3.get(pid).is_hub and mgr3.active.id == pid


def test_an_offline_edit_is_noted_and_only_a_hub_change_since_is_a_loss(tmp_path):
    """An edit to a hub project the hub does not list (no link) is not to be
    published: bump_hub returns nothing and notes the version the edits started
    from, beside the cache folder (across a restart). The hub still at that
    version → nothing lost (ours goes up). The hub changed since (newer, EQUAL or
    even older than our bumped copy) → offline_loss names what applying it would
    replace. Applying a record settles the note."""
    reg, cache = str(tmp_path / "projects.json"), str(tmp_path / "hub_cache")
    mgr = ProjectManager(reg, hub_cache_dir=cache)
    hp = mgr.apply_hub_record(_rec("h1", "Shared", version=3, sources=["a/b"]))
    assert mgr.bump_hub(hp)["version"] == 4              # listed: publish it
    assert mgr.offline_base("h1") is None
    mgr.set_hub_offline()
    with open(hp.layout_path("Bench_offline"), "w", encoding="utf-8") as fh:
        fh.write("{}")
    assert mgr.bump_hub(hp) == {} and hp.version == 5    # offline: noted, not sent
    assert mgr.bump_hub(hp) == {} and hp.version == 6
    assert mgr.offline_base("h1") == 4                   # the first edit's base
    assert sorted(os.listdir(cache)) == ["h1", "h1.applied", "h1.offline"]

    mgr2 = ProjectManager(reg, hub_cache_dir=cache)      # restart
    h = mgr2.get("h1")
    assert mgr2.offline_base("h1") == 4
    same = _rec("h1", "Shared", version=4, sources=["a/b"])
    assert mgr2.offline_loss(same) == []                 # the hub did not change it
    for v in (7, 6, 5):                                  # it did (more, as, fewer edits)
        theirs = _rec("h1", "Colleague", version=v, sources=["a/b", "c/d"])
        assert mgr2.offline_loss(theirs) == ["name", "channels",
                                             "layout “Bench_offline”"]
    assert mgr2.offline_loss({**_rec("h1", "", version=9), "deleted": True}) == []
    ours = h.to_record()
    assert mgr2.offline_loss({**ours, "version": 9}) == []   # nothing would be lost
    mgr2.apply_hub_record({**ours, "version": 9})
    assert mgr2.offline_base("h1") is None and h.version == 9
    # force: an older record still applies (the hub wins a conflict)
    assert mgr2.apply_hub_record(_rec("h1", "Older", version=2), force=True) is h
    assert h.name == "Older" and h.version == 2


def test_a_tombstone_hides_the_cache_unless_it_holds_offline_edits(tmp_path):
    """The hub deleted a project: its cache folder stays but is not listed again
    (it used to come back at every start, the ACTIVE project if it was). A copy
    holding offline edits is kept, listed offline, so that work is not hidden;
    ⌫ Remove (forget_hub) hides it. A hub listing a hidden project again shows it."""
    reg, cache = str(tmp_path / "projects.json"), str(tmp_path / "hub_cache")
    mgr = ProjectManager(reg, hub_cache_dir=cache)
    mgr.track(str(tmp_path / "loc"), "Local")
    plain = mgr.apply_hub_record(_rec("h1", "Plain", version=2))
    worked = mgr.apply_hub_record(_rec("h2", "Worked on", version=2))
    mgr.set_hub_offline()
    mgr.bump_hub(worked)
    for pid in ("h1", "h2", "never-cached"):
        mgr.apply_hub_record(_rec(pid, "", version=3, deleted=True))
    assert mgr.get("h1") is None and mgr.get("h2") is worked
    assert not mgr.is_on_hub("h2")
    assert os.path.isfile(os.path.join(plain.path, "project.json"))
    assert not os.path.exists(os.path.join(cache, "never-cached.hidden"))
    mgr2 = ProjectManager(reg, hub_cache_dir=cache)      # restart
    assert mgr2.get("h1") is None and mgr2.get("h2") is not None
    mgr2.forget_hub("h2")
    assert mgr2.get("h2") is None
    assert ProjectManager(reg, hub_cache_dir=cache).get("h2") is None
    mgr2.apply_hub_record(_rec("h1", "Back", version=4))
    assert ProjectManager(reg, hub_cache_dir=cache).get("h1").name == "Back"


def test_removing_the_active_local_project_hands_it_to_the_app(tmp_path):
    """⌫ Remove of the ACTIVE local project left no active project (the app's
    switch then refused to run): it is handed to the app to land elsewhere. A
    share keeps it active (its ☁ copy has the same id)."""
    mgr = ProjectManager(str(tmp_path / "projects.json"),
                         hub_cache_dir=str(tmp_path / "hub_cache"))
    a = mgr.track(str(tmp_path / "a"), "A")
    b = mgr.track(str(tmp_path / "b"), "B")
    mgr.set_active(a.id)
    mgr.untrack(a.id)
    assert mgr.active is None and mgr.take_gone_active() is a
    mgr.set_active(b.id)
    mgr.apply_hub_record(mgr.share_to_hub(b.id))
    mgr.untrack(b.id)
    assert mgr.active.id == b.id and mgr.active.is_hub
    assert mgr.take_gone_active() is None
