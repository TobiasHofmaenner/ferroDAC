"""``ferroDAC --migrate --dry-run`` (ferrodac/migrate.py; DESIGN §8.2, the backup floor):
what the report says about a data folder with one project of every kind, and above all
that it writes nothing but the report, whatever the user's git settings are and whatever
lies in the folder. Qt-free and offline, so it runs on Windows too."""

import json
import os
import shutil
import subprocess
import sys
import time
import types

import pytest

from ferrodac import migrate
from ferrodac.core.projectgit import ProjectRepo

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ASKED = {"field": "layout/panels[chart-1]/title", "label": 'Chart "Pressure" > title',
         "base": "Pressure", "in_force": "P main", "values": [
             {"value": "Chamber pressure", "by": "Ben", "bench": "bench-2",
              "at": "2026-12-20T10:12:03Z", "commit": "ab12cd34"},
             {"value": "P main", "by": "Anna", "bench": "bench-1",
              "at": "2026-12-20T10:14:40Z", "commit": "9f8e7d65"}]}


@pytest.fixture
def gitconfig(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = Anna\n\temail = anna@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return cfg


def _git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=check)


def _write(folder, files):
    for rel, content in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content),
                        encoding="utf-8")


def _project(folder, name, pid=None, commit=True, **files):
    _write(folder, {"project.json": {"id": pid or folder.name, "name": name},
                    "layouts/Main.json": {"version": 1, "layout": {"panels": []}},
                    "docs/notes.md": "# Notes\n", "working.json": {}, **files})
    if commit:
        assert ProjectRepo(str(folder)).commit("first")
    return folder


def make_lab(root):
    """``(data folder, the folders outside it)`` with one project of every kind."""
    data, else_where = root / "Documents" / "ferroDAC", root / "projects"
    hub = data / "hub_cache"
    local = _project(else_where / "leak-test", "Leak test 2026", "leak")
    own = _project(else_where / "cryostat", "Cryostat", "cryo")
    thesis = _project(else_where / "thesis", "Thesis plots")
    ProjectRepo(str(thesis)).set_remote("https://git.invalid/thesis.git")
    _write(thesis, {"docs/notes.md": "# Notes\nchanged\n"})
    _project(hub / "cryo", "Cryostat", commit=False)
    bake = _project(hub / "bake", "Bake-out cell 3")
    _write(bake, {"docs/notes.md": "# Notes\nchanged\n", "docs/Prüfbericht.md": "new\n"})
    pump = _project(hub / "pump", "Pump-down stand")
    ProjectRepo(str(pump)).set_remote("https://hub.invalid/pump.git")
    ok, line = ProjectRepo(str(pump)).back_up(str(data / "pre-1.5.0"), "Pump-down-stand")
    assert ok and line
    lost = _project(hub / "lost", "Mass spectrometer")
    ProjectRepo(str(lost)).back_up(str(data / "pre-1.5.0"), "Mass-spectrometer")
    os.remove(ProjectRepo(str(lost)).backup()["bundle"])
    asked = _project(hub / "asked", "Vacuum oven", **{
        "layouts/Main.json": {"version": 1, "layout": {"panels": [
            {"id": "chart-1", "kind": "chart", "title": "P main"}]}, "_conflicts": [ASKED]},
        "layouts/Old.json": '{"version": 1, "layout": {"pan',
        "procedures/instances.json": []})
    assert asked
    merge = _project(hub / "merge", "Sputter chamber")
    _git(merge, "checkout", "-q", "-b", "other")
    _write(merge, {"docs/notes.md": "# Theirs\n"})
    _git(merge, "commit", "-q", "-am", "theirs")
    _git(merge, "checkout", "-q", "main")
    _write(merge, {"docs/notes.md": "# Ours\n"})
    _git(merge, "commit", "-q", "-am", "ours")
    assert _git(merge, "merge", "other", check=False).returncode
    _project(hub / "fresh", "Furnace", commit=False)
    _write(hub / "broken", {"project.json": '{"id": "broken", "na'})
    _project(hub / "ferrodac-lab", "Lab")
    _project(hub / "removed", "Old test bench")
    (hub / "removed.hidden").write_text("{}")
    _write(data, {"projects.json": {"active": "leak", "projects": [
        str(local), str(own), str(thesis), str(else_where / "usb-stick" / "beam-time")]}})
    return data, else_where


@pytest.fixture
def lab(tmp_path, gitconfig):
    return make_lab(tmp_path / "world")


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """``run(data, *args)``: the command line on a data folder. (exit code, report)"""
    def go(data, *args):
        monkeypatch.setattr("ferrodac.datafolder.default_data_folder", lambda: str(data))
        out = tmp_path / "report.txt"
        code = migrate.main(["--migrate", "--dry-run", "--out", str(out), *args])
        assert str(out) in capsys.readouterr().out
        return code, out.read_text(encoding="utf-8")
    return go


def _about(text, name):
    """What the report says about one project, on one line."""
    [part] = [p for p in text.split("\n\n") if p.startswith(name + "\n")]
    return " ".join(part.split())


# -- what it says ----------------------------------------------------------------------

def test_the_report_on_a_data_folder_with_every_kind_of_project(lab, run):
    data, else_where = lab
    code, text = run(data)
    assert code == 1
    assert text.startswith("What ferroDAC 1.5.0 will find in your data folder\n")
    assert "Projects (14)" in text

    said = _about(text, "Leak test 2026")
    assert "ID leak" in said and str(else_where / "leak-test") in said
    assert "on this PC only" in said and "Backup none needed: nobody else" in said
    said = _about(text, "Thesis plots")                  # nobody syncs it but its owner
    assert "on this PC, and connected to a shared repository" in said
    assert "docs/notes.md. It is entered there before the first Pull (Project ▸ " \
        "History…)." in said and "Backup will be made before the first Pull" in said
    said = _about(text, "Bake-out cell 3")
    assert "Kind shared on the hub." in said
    assert "2 files changed since the last entry in the project's history: docs/notes.md, " \
           "docs/Prüfbericht.md. They are entered there before the first sync." in said
    assert "Backup will be made before the first sync, about 1 MB. There is room for it." \
        in said
    assert "Shared files 2 looked at, all can be read." in said and "!" not in said
    said = _about(text, "Pump-down stand")
    bundle = ProjectRepo(str(data / "hub_cache" / "pump")).backup()["bundle"]
    assert f": {bundle}" in said and "Backup made on " in said and "!" not in said
    assert "! Its backup is gone: " in _about(text, "Mass spectrometer")
    said = _about(text, "Vacuum oven")
    assert "Shared files 4 looked at, 2 cannot be read." in said
    assert "! layouts/Old.json cannot be read: its content is damaged (not readable as " \
           "JSON" in said
    assert "! procedures/instances.json cannot be read: its content is damaged (not a " \
           "JSON object)" in said
    assert '! layouts/Main.json: people changed the same thing differently, and 1 question ' \
           'is still open. Chart "Pressure" > title: "Chamber pressure" (Ben, bench-2) or ' \
           '"P main" (Anna, bench-1).' in said
    assert "! A merge was begun in this folder and never finished." in \
        _about(text, "Sputter chamber")
    said = _about(text, "Furnace")
    assert "none yet. It begins before the first sync, with all the files." in said
    assert "Backup will be made" in said
    said = _about(text, "broken")
    assert "! ferroDAC cannot open it: its project.json cannot be read" in said
    assert "Backup" not in said
    assert "! Its folder is not there." in _about(text, "beam-time")
    assert "the Lab" in _about(text, "Lab") and "none needed" in _about(text, "Lab")
    assert "was deleted on the hub, or removed here" in _about(text, "Old test bench")
    [own, hub] = [p for p in text.split("\n\n") if p.startswith("Cryostat\n")]
    assert "this is your own copy" in " ".join(own.split() + hub.split())
    assert "ferroDAC works in your own folder" in " ".join(own.split() + hub.split())

    # the summary: first what somebody has to do, each with its project
    summary = text[text.index("\nSummary\n"):]
    todo, rest = summary.split("\n\n- ")
    rest = rest.split("\n- ")
    assert "7 things need your attention" in text and todo.count("\n     -> ") == 7
    for name in ("Vacuum oven", "Sputter chamber", "Mass spectrometer", "broken",
                 "beam-time"):
        assert f". {name}: " in todo, name
    # (Cryostat, Thesis plots, Bake-out, Furnace, Vacuum oven, Sputter)
    assert rest[0] == "6 projects get their backup by themselves, together about 6 MB."
    assert rest[1:] == ["2 projects have their backup already.",
                        "4 projects need no backup.\n"]


def test_nothing_to_do_is_exit_code_0(tmp_path, gitconfig, run):
    code, text = run(tmp_path / "never used")
    assert code == 0 and "Everything is fine" in text and "There are none here." in text
    assert not (tmp_path / "never used").exists()
    data = tmp_path / "data"
    _project(data / "projects" / "Default", "Default")        # (no list of projects yet)
    code, text = run(data)
    assert code == 0 and "on this PC only" in _about(text, "Default")


def test_too_little_room_for_the_backups_is_said_first(lab, run, monkeypatch):
    from ferrodac.store import retention
    monkeypatch.setattr(retention, "free_bytes", lambda path: retention.FLOOR_BYTES)
    code, text = run(lab[0])
    assert code == 1 and "There is not enough room for it." in _about(text, "Furnace")
    todo = text[text.index("Please see to this:"):]
    assert todo.split("\n")[2].startswith("  1. There is not enough room for the backups")


def test_without_git_the_rest_is_still_said(lab, run, monkeypatch):
    from ferrodac.core.gitbin import GIT_MISSING, GitProbe
    monkeypatch.setattr(migrate, "probe_git", lambda: GitProbe(False, error=GIT_MISSING))
    code, text = run(lab[0])
    assert code == 1 and "1. git is not installed. ferroDAC needs git" in text
    said = _about(text, "Vacuum oven")
    assert "not looked at, as git does not run" in said and "layouts/Old.json" in said


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="needs a second disk")
def test_a_project_on_another_disk_is_said_to_be(tmp_path, gitconfig, run):
    import tempfile
    with tempfile.TemporaryDirectory(dir="/dev/shm") as d:
        if os.stat(d).st_dev == os.stat(tmp_path).st_dev:
            pytest.skip("the temp folder is on /dev/shm")
        away = os.path.join(d, "away")
        shutil.copytree(_project(tmp_path / "away", "Away"), away)
        _write(tmp_path / "data", {"projects.json": {"projects": [away]}})
        assert "(another disk than the data folder)" in _about(run(tmp_path / "data")[1],
                                                               "Away")


# -- the folders ferroDAC works in, and no others ----------------------------------------

def _manager(data):
    """What ferroDAC does with the data folder at a start (ui/app.py _setup_projects)."""
    from ferrodac.core.projects import ProjectManager
    mgr = ProjectManager(str(data / "projects.json"), hub_cache_dir=str(data / "hub_cache"))
    mgr.ensure_default(default_dir=str(data / "projects" / "Default"),
                       legacy_root=str(data / "projects"))
    return mgr


def test_the_folder_that_sharing_left_behind_is_not_the_one_to_look_at(tmp_path, gitconfig,
                                                                       run):
    """A bench shares its only project: ferroDAC works in the hub copy from then on, and
    the folder in projects/ stays behind. What is wrong in the copy was not seen, and the
    folder that nobody opens any more was promised a backup."""
    data = tmp_path / "data"
    mgr = _manager(data)
    old = mgr.active
    old.rename("Bake-out")
    mgr.apply_hub_record(mgr.share_to_hub(old.id), optimistic=True)     # _share_project
    mgr.untrack(old.id)
    copy = data / "hub_cache" / old.id
    _write(copy, {"docs/notes.md": "one\n"})
    assert ProjectRepo(str(copy)).commit("first")
    _write(copy, {"layouts/Main.json": '{"cut'})
    code, text = run(data)
    [there] = _manager(data).projects()
    assert there.is_hub and os.path.isfile(old.path + "/project.json")
    said = _about(text, "Bake-out")
    assert code == 1 and "Projects (1)" in text and str(copy) in said
    assert "Kind shared on the hub." in said and "! layouts/Main.json cannot be read" in said
    assert "1 file changed" in said and "Backup will be made before the first sync" in said


def _case_left_behind(data, listed):
    _project(data / "hub_cache" / "p1", "Shared")
    _project(data / "projects" / "Default", "Shared, before", "p1")


def _case_left_behind_beside_others(data, listed):
    _case_left_behind(data, listed)
    _project(data / "projects" / "Two", "Never shared", "p2")


def _case_left_behind_and_a_list(data, listed):
    _case_left_behind(data, listed)
    listed.append(_project(data.parent / "else" / "own", "Own", "p3"))


def _case_removed_here(data, listed):                    # … so the old folder is back
    _case_left_behind(data, listed)
    (data / "hub_cache" / "p1.hidden").write_text("{}")


def _case_own_folder_of_a_shared_one(data, listed):
    _project(data / "hub_cache" / "p1", "Shared")
    listed.append(_project(data.parent / "else" / "clone", "Shared, own", "p1"))


def _case_twice_in_the_list(data, listed):
    listed += [_project(data.parent / "else" / n, n, "p1") for n in ("one", "two")]


def _case_none_in_the_list_can_be_opened(data, listed):
    _project(data / "projects" / "Default", "Default", "p1")
    listed += [_project(data.parent / "else" / "lab", "Lab", "ferrodac-lab"),
               _project(data.parent / "else" / "broken", "Broken")]
    _write(listed[-1], {"project.json": '{"id": "bro'})


def _case_saved_with_a_byte_order_mark(data, listed):
    listed += [_project(data.parent / "else" / n, n, n) for n in ("one", "two")]
    mark = listed[0] / "project.json"
    mark.write_bytes(b"\xef\xbb\xbf" + mark.read_bytes())


def _case_copies_that_do_not_count(data, listed):
    for name, pid in (("p1", "p9"), ("not safe!", "not safe!"), ("ferrodac-lab", ""),
                      ("p2", "")):
        _project(data / "hub_cache" / name, name, pid)
    listed.append(_project(data.parent / "else" / "own", "Own", "p3"))


@pytest.mark.parametrize("case", [
    _case_left_behind, _case_left_behind_beside_others, _case_left_behind_and_a_list,
    _case_removed_here, _case_own_folder_of_a_shared_one, _case_twice_in_the_list,
    _case_none_in_the_list_can_be_opened, _case_saved_with_a_byte_order_mark,
    _case_copies_that_do_not_count], ids=lambda case: case.__name__[6:])
def test_it_looks_at_the_folders_that_ferrodac_opens(tmp_path, gitconfig, run, case):
    data = tmp_path / "data"
    listed = []
    case(data, listed)
    _write(data, {"projects.json": {"projects": [str(p) for p in listed]}})
    _found, _shared, opened, _why = migrate._folders(str(data))
    opened = {pid: p for pid, p in opened.items() if pid != "ferrodac-lab"}
    unused = [f for f in migrate.look(str(data))[0]
              if any(what == "Kind" and said.startswith(("not used", "the hub's copy", "a co"))
                     for what, said in f.facts)]
    really = {p.id: migrate._key(p.path) for p in _manager(data).projects()}
    assert opened == really
    assert not {migrate._key(f.path) for f in unused} & set(really.values())


# -- the next sync -------------------------------------------------------------------------

def _chart(*titles):
    return {"version": 1, "layout": {"panels": [
        {"id": f"chart-{n}", "kind": "chart", "title": t} for n, t in enumerate(titles, 1)]}}


@pytest.fixture
def team(tmp_path, gitconfig):
    """``team(files, theirs, committed, changed)``: the data folder of a bench with one hub
    project. All have had ``files``. ``theirs`` a colleague has pushed and this PC has fetched,
    ``committed`` and ``changed`` were done here, and the last is not committed. None as a file:
    deleted. A file over 1 MB is one letter many times."""
    def put(folder, files):
        for rel, content in files.items():
            if content is None:
                (folder / rel).unlink()
            elif isinstance(content, bytes):
                (folder / rel).parent.mkdir(parents=True, exist_ok=True)
                (folder / rel).write_bytes(content)
            else:
                _write(folder, {rel: content})

    def make(files, theirs=None, committed=None, changed=None):
        data = tmp_path / "data"
        here = _project(data / "hub_cache" / "oven", "Oven", commit=False)
        put(here, files)
        ProjectRepo(str(here)).commit("first")
        hub = tmp_path / "hub.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", hub], check=True)
        _git(here, "remote", "add", "origin", hub.as_posix())
        _git(here, "push", "-q", "origin", "main")
        subprocess.run(["git", "clone", "-q", hub, tmp_path / "colleague"], check=True)
        if theirs:
            put(tmp_path / "colleague", theirs)
            _git(tmp_path / "colleague", "add", "-A")
            _git(tmp_path / "colleague", "commit", "-q", "-m",
                 "Theirs\n\nferroDAC-Version: 1.5.0\nBench: ferrodac@Ben")
            _git(tmp_path / "colleague", "push", "-q")
        if committed:
            put(here, committed)
            ProjectRepo(str(here)).commit("ours")
        _git(here, "fetch", "-q")
        put(here, changed or {})
        return data
    return make


def test_what_the_next_sync_will_do(team, run, tmp_path, monkeypatch):
    """Also with what is not committed yet, which is the usual state before an update."""
    text = "one\ntwo\nthree\nfour\nfive\n"
    data = team(
        {"layouts/Main.json": _chart("One", "Two", "Three"), "docs/a.md": text, "docs/b.md": text,
         "docs/old.md": "old\n", "photo.jpg": b"\0" * 9, "video.dat": b"0" * (5 << 20),
         "docs/Prüf 1.md": "x\n"},
        theirs={"layouts/Main.json": _chart("One", "Ben's", "Three B"), "docs/old.md": None,
                "docs/a.md": text.replace("one", "ONE"), "docs/b.md": "Ben\n", "new.csv": "1\n",
                "photo.jpg": b"\0Ben", "video.dat": b"\0Ben", "docs/Prüf 1.md": "y\n"},
        committed={"docs/a.md": text.replace("five", "FIVE")},
        changed={"layouts/Main.json": _chart("Anna's", "Two", "Three A"), "docs/b.md": "Anna\n",
                 "photo.jpg": b"\0Anna", "video.dat": b"1" * (5 << 20), "mine.csv": "2\n"})
    before, temp = _snapshot(tmp_path), tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    code, report = run(data)
    said = _about(report, "Oven")
    assert code == 0
    assert "Next sync 8 files will change here, as far as this PC has fetched." in said
    assert "As the others have them: docs/Prüf 1.md, new.csv." in said
    assert "With the changes of both sides: docs/a.md, layouts/Main.json." in said
    assert "Deleted, as the others did: docs/old.md." in said
    for name, copy in (("docs/b.md", "docs/b"), ("photo.jpg", "photo"), ("video.dat", "video")):
        assert f"{name} is different on both sides and cannot be put together: this PC's " \
            f"stays, and theirs is copied to conflicts/{copy} (Ben 20" in said
    assert 'In layouts/Main.json both have changed the same: Chart "Three" > title. One of ' \
        "the two counts until somebody says which is right." in said
    # All of it was only computed: nothing has changed, and nothing is left.
    assert not [*temp.iterdir()]
    temp.rmdir()
    after = _snapshot(tmp_path)
    assert {p for p in after if after[p] != before.get(p)} <= {
        str(tmp_path), str(tmp_path / "report.txt")} and before.keys() <= after.keys()


def test_the_next_sync_has_nothing_to_do(team, run, tmp_path):
    data = team({}, changed={"docs/notes.md": "# Notes\nmine\n"})
    said = _about(run(data)[1], "Oven")
    assert "Next sync nothing new from the others, as far as this PC has fetched." in said
    here = data / "hub_cache" / "oven"
    _git(here, "update-ref", "-d", "refs/remotes/origin/main")
    assert "Next sync nothing can be said yet: this PC has not fetched" in _about(
        run(data)[1], "Oven")


def test_the_record_that_the_hub_has_sent_is_known(team, run):
    """Both have taken in the record with chart 2, and Ben has given it another name since. For
    git both have made a chart 2 of their own."""
    from ferrodac.core import recordmerge as R
    two, new = _chart("One", "Two"), _chart("One", "Ben's")
    data = team({"layouts/Main.json": _chart("One")}, changed={"layouts/Main.json": two})
    here = data / "hub_cache" / "oven"
    files = {r: (here / r).read_bytes() for r in ("project.json", "layouts/Main.json")}
    colleague = here.parents[2] / "colleague"
    _write(colleague, {"layouts/Main.json": new})
    _git(colleague, "commit", "-qam", "x\n\nferroDAC-Version: 1.5.0\nferroDAC-Record: 7")
    _git(colleague, "push", "-q")
    _git(here, "fetch", "-q")
    said = _about(run(data)[1], "Oven")
    assert "With the changes of both sides: layouts/Main.json" in said      # (three charts)
    record = R.record_of(files, {}, 7, "2026-12-20T10:00:00+00:00")
    _write(data, {"hub_cache/oven.applied": {"version": 7, "at": 1, "record": record}})
    said = _about(run(data)[1], "Oven")
    assert "As the others have it: layouts/Main.json." in said and "both" not in said


def test_the_repository_of_another_project_is_said_beforehand(team, run, tmp_path):
    data = team({})
    here = data / "hub_cache" / "oven"
    (here / "project.json").write_text(json.dumps({"id": "oven", "name": "Mine"}))
    _git(here, "checkout", "-q", "--orphan", "new")
    _git(here, "commit", "-qam", "a history of its own")
    _git(here, "branch", "-M", "main")
    _write(tmp_path / "colleague", {"project.json": {"id": "x", "name": "Furnace"}})
    _git(tmp_path / "colleague", "commit", "-qam", "x")
    _git(tmp_path / "colleague", "push", "-q")
    _git(here, "fetch", "-q")
    code, text = run(data)
    assert code == 1 and '! It cannot be synced: the repository belongs to another project, ' \
        '"Furnace".' in _about(text, "Mine")


def test_a_preview_that_is_stopped_leaves_nothing(team, run, tmp_path, monkeypatch):
    data = team({}, theirs={"docs/notes.md": "Ben\n"}, changed={
        "docs/notes.md": "Anna\n", "new.dat": os.urandom(5 << 20)})
    before, temp, seen = _snapshot(data), tmp_path / "temp", []
    temp.mkdir()

    def stopped(self, *_a):
        seen.append((self.git, sum(p.stat().st_size for p in temp.rglob("*") if p.is_file())))
        self.git.blob(self.git.store([b"x"])[0])        # (a process that waits for more)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr("tempfile.tempdir", str(temp))
        m.setattr(migrate.GitMerge, "plan", stopped)
        with pytest.raises(KeyboardInterrupt):
            run(data)
    ((git, size),) = seen
    assert 0 < size < 1 << 20                   # (nothing of the large file, but it is known)
    assert not [*temp.iterdir()] and not git._readers and _snapshot(data) == before


@pytest.mark.skipif(os.name != "posix", reason="Windows ends a process without a word to it")
def test_a_preview_that_is_ended_from_outside_leaves_nothing(team, tmp_path):
    data = team({}, theirs={"docs/notes.md": "Ben\n"}, changed={"docs/notes.md": "Anna\n"})
    before, temp, slow = _snapshot(data), tmp_path / "temp", tmp_path / "bin"
    temp.mkdir()
    slow.mkdir()
    (slow / "git").write_text(f"""#!/bin/sh
for x; do [ "$x" = merge-base ] && touch '{tmp_path}/here' && sleep 60; done
exec '{shutil.which("git")}' "$@"
""")
    (slow / "git").chmod(0o755)
    code = ("import sys; from ferrodac import datafolder, migrate\n"
            "datafolder.default_data_folder = lambda: sys.argv[1]\n"
            "sys.exit(migrate.main(['--migrate', '--dry-run', '--out', sys.argv[2]]))")
    p = subprocess.Popen([sys.executable, "-c", code, str(data), str(tmp_path / "out.txt")],
                         cwd=_ROOT, env={**os.environ, "TMPDIR": str(temp),
                                         "PATH": f"{slow}{os.pathsep}{os.environ['PATH']}"})
    for _ in range(600):
        if (tmp_path / "here").exists():
            break
        time.sleep(.05)
    assert [*temp.iterdir()] and p.poll() is None
    p.terminate()
    assert p.wait(20) == 143
    assert not [*temp.iterdir()] and _snapshot(data) == before


# -- it writes nothing but the report ----------------------------------------------------

def _snapshot(folder):
    """{path: (mode, size, times, bytes)} of everything under ``folder``, .git included."""
    seen = {}
    for root, _dirs, files in os.walk(folder):
        for path in [root, *(os.path.join(root, n) for n in files)]:
            st = os.lstat(path)
            content = b""
            if path != root:
                with open(path, "rb") as fh:
                    content = fh.read()
            seen[path] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, content)
    return seen


def test_it_changes_nothing(lab, run, tmp_path, gitconfig, monkeypatch):
    """Every byte, time and mode, and the list of files, with git settings that start a
    program at every occasion a ``git status`` has. The same command as a user types it
    is the control: it rewrites the index and starts all of them."""
    data, _else_where = lab
    bake = data / "hub_cache" / "bake"
    _write(bake, {".gitattributes": "*.json filter=trap\n", "sources.json": {"sources": []}})
    _git(bake, "update-ref", "refs/remotes/origin/main", "HEAD")      # (as after a fetch)
    same = bake / "layouts" / "Main.json"
    os.utime(same, (1_700_000_000, 1_700_000_000))    # touched, not changed: git must read
    marks = {k: tmp_path / f"ran-{k}" for k in ("monitor", "hook", "filter")}
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "post-index-change"
    hook.write_text(f'#!/bin/sh\ntouch "{marks["hook"].as_posix()}"\n', newline="\n")
    hook.chmod(0o755)

    def value(command):
        return '"' + command.replace("\\", "\\\\").replace('"', '\\"') + '"'
    gitconfig.write_text(
        f"[core]\n\thooksPath = {value(hooks.as_posix())}\n\tfsmonitor = "
        + value(f'touch "{marks["monitor"].as_posix()}" #')
        + '\n[filter "trap"]\n\trequired = true\n\tclean = '
        + value(f'touch "{marks["filter"].as_posix()}"; cat') + "\n", newline="\n")

    before = _snapshot(tmp_path / "world")
    code, text = run(data)
    assert code == 1 and "docs/Prüfbericht.md" in _about(text, "Bake-out cell 3")
    assert _snapshot(tmp_path / "world") == before
    assert not [k for k, mark in marks.items() if mark.exists()]

    monkeypatch.setattr("ferrodac.datafolder.default_data_folder", lambda: str(data))
    assert migrate.main(["--migrate", "--dry-run"]) == 1      # into the data folder
    after = _snapshot(tmp_path / "world")
    [report] = after.keys() - before.keys()
    assert os.path.dirname(report) == str(data)
    assert os.path.basename(report).startswith("ferroDAC-1.5.0-preview-20")
    assert {p for p in before if after[p] != before[p]} == {str(data)}    # its listing

    index = (bake / ".git" / "index").read_bytes()
    _git(bake, "status")
    assert (bake / ".git" / "index").read_bytes() != index
    assert [k for k, mark in marks.items() if mark.exists()] == list(marks)


def test_it_runs_beside_a_running_ferrodac(lab, run):
    from ferrodac.core import folderlock
    lock = folderlock.take(str(lab[0]))
    try:
        assert run(lab[0])[0] == 1
    finally:
        lock.release()


def test_a_file_that_is_being_written_is_read_again(tmp_path, gitconfig, run,
                                                    monkeypatch):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    layout = folder / "layouts" / "Main.json"
    whole = layout.read_text()
    layout.write_text(whole[:9])
    waited = []

    def written(seconds):
        waited.append(seconds)
        layout.write_text(whole)
    # (only its own: waiting for a git to end sleeps too, on a busy PC)
    monkeypatch.setattr(migrate, "time", types.SimpleNamespace(**{**vars(time),
                                                                  "sleep": written}))
    code, text = run(data)
    assert code == 0 and len(waited) == 1, text
    assert migrate._json(str(folder / "gone.json")) == (None, "")


def test_a_folder_that_goes_while_it_looks_is_no_complaint(tmp_path, gitconfig, run,
                                                           monkeypatch):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    (folder / "reports" / "run_1").mkdir(parents=True)
    real = os.walk

    def walk(top, onerror=None):
        for root, dirs, files in real(top, onerror=onerror):
            yield root, dirs, files                      # its folders are read by now …
            if "run_1" in dirs:
                os.rmdir(os.path.join(root, "run_1"))    # … and opened only next
    monkeypatch.setattr(migrate.os, "walk", walk)
    code, text = run(data)
    assert code == 0 and not (folder / "reports" / "run_1").exists(), text


# -- whatever lies there -----------------------------------------------------------------

@pytest.mark.parametrize("registry", [
    "", "{not json", "[]", '{"projects": 5}', '{"projects": [null, 7, [], {}]}',
    '{"projects": ["", ".", "\\u0000", "C:\\\\Users\\\\Ben\\\\p", "//localhost/none/p"]}'],
    ids=["empty", "broken", "list", "number", "no-paths", "odd-paths"])
def test_any_list_of_projects(tmp_path, gitconfig, run, registry):
    data = tmp_path / "data"
    _project(data / "hub_cache" / "p1", "P")
    _write(data, {"projects.json": registry})
    code, text = run(data)
    assert "Kind shared on the hub." in _about(text, "P")
    if registry in ("", "{not json", "[]"):
        assert code == 1 and "The list of your projects (" in " ".join(text.split())


@pytest.mark.parametrize("meta", [
    "", "[1]", "null", "{}", '{"id": 5, "name": ["x"]}', '{"id": "p1", "name": "a\\nb\\u202e"}',
    '{"id": "p2"}', '{"id": "p1", "name": "\\ud800"}', "[" * 5000, "\xff\xfe"],
    ids=["empty", "list", "null", "no-id", "odd-types", "odd-name", "other-id",
         "half-character", "deep", "utf16"])
def test_any_project_json(tmp_path, gitconfig, run, meta):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    (folder / "project.json").write_text(meta, encoding="utf-8")
    _write(data, {"hub_cache/p1/.git/ferrodac/backup.json": "[1, 2]"})
    code, text = run(data)
    assert "Projects (1)" in text and "could not be looked at" not in text
    assert "a b" in text or '"a' not in meta


@pytest.mark.parametrize("note", [
    {"head": "x"}, {"head": "x", "at": 5, "bundle": ["y"]}, {"at": "2026-12-24T10:00:00Z"}])
def test_any_note_of_a_backup(tmp_path, gitconfig, run, note):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    _write(folder, {".git/ferrodac/backup.json": {"pre-1.5.0": note}})
    code, text = run(data)
    assert "could not be looked at" not in text and code == bool(note.get("head"))


def test_a_broken_clone_is_a_line_and_not_the_folder_above(tmp_path, gitconfig, run):
    """Where .git is broken, git takes the next one above: a data folder that lies in
    somebody's own repository would be reported on instead."""
    _write(tmp_path / "data", {"mine.txt": "x"})
    assert ProjectRepo(str(tmp_path / "data")).commit("somebody's own")
    folder = _project(tmp_path / "data" / "hub_cache" / "p1", "P")
    (folder / ".git" / "HEAD").write_text("")
    code, text = run(tmp_path / "data")
    assert code == 1
    assert "! git cannot look into this folder: fatal: not a git repository" in \
        _about(text, "P")


def _object(folder, name):
    """The file of a loose object, which git makes read-only."""
    sha = _git(folder, "rev-parse", name).stdout.strip()
    path = folder / ".git" / "objects" / sha[:2] / sha[2:]
    path.chmod(0o644)
    return path


@pytest.mark.parametrize("damage, why", [
    (lambda p: _object(p, "HEAD~1:docs/notes.md").write_bytes(b""), "is empty"),
    (lambda p: _object(p, "HEAD~1:docs/notes.md").unlink(), "fatal: unable to read"),
    (lambda p: (p / ".git" / "refs" / "heads" / "main").write_bytes(b"\0" * 41),
     "refs/heads/main")], ids=["empty-object", "lost-object", "empty-branch"])
def test_a_damaged_history_is_said_before_it_stops_the_sync(tmp_path, gitconfig, run,
                                                            damage, why):
    """A crash leaves an empty file in .git, and 1.4.6 goes on: it does not need that
    one. The backup needs all of them, so nothing would sync any more."""
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    _write(folder, {"docs/notes.md": "# Notes, second\n"})
    repo = ProjectRepo(str(folder))
    assert repo.commit("second") and run(data)[0] == 0
    damage(folder)
    before = _snapshot(folder)
    code, text = run(data)
    assert _snapshot(folder) == before
    said = _about(text, "P")
    assert code == 1 and "! Part of its history is damaged on this PC: " in said
    assert why in said and "Backup cannot be made." in said
    assert "git fsck" in text[text.index("Please see to this"):]
    assert not repo.back_up(str(tmp_path / "bk"))[0]                 # it is as it says


def test_a_damaged_index_is_said_in_words_that_name_it(tmp_path, gitconfig, run):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    (folder / ".git" / "index").write_bytes(b"\0" * 300)
    code, text = run(data)
    assert code == 1 and "fatal: index file corrupt." in _about(text, "P")


def test_a_clone_without_its_whole_history_is_said_to_be(tmp_path, gitconfig, run):
    whole = _project(tmp_path / "whole", "P", "p1")
    _write(whole, {"docs/notes.md": "# Notes, second\n"})
    assert ProjectRepo(str(whole)).commit("second")
    data = tmp_path / "data"
    folder = data / "hub_cache" / "p1"
    subprocess.run(["git", "clone", "-q", "--depth", "1", whole.as_uri(), str(folder)],
                   check=True, capture_output=True)
    note = "It works only together with this folder"
    code, text = run(data)
    assert code == 0 and note in _about(text, "P")
    assert ProjectRepo(str(folder)).back_up(str(tmp_path / "bk"))[0]
    code, text = run(data)
    assert code == 0 and "Backup made on" in _about(text, "P") and note in _about(text, "P")


def test_what_nobody_thought_of_is_a_line_too(lab, run, monkeypatch):
    real = migrate.open_conflicts

    def fails(schema, doc):
        if "_conflicts" in doc:
            raise RuntimeError("never seen")
        return real(schema, doc)
    monkeypatch.setattr(migrate, "open_conflicts", fails)
    code, text = run(lab[0])
    assert code == 1 and "Projects (14)" in text
    assert "! It could not be looked at: RuntimeError: never seen." in \
        _about(text, "Vacuum oven")


@pytest.mark.skipif(os.name != "posix", reason="such names exist only there")
def test_names_that_are_no_text_and_files_that_are_none(tmp_path, gitconfig, run):
    data = tmp_path / "data"
    folder = _project(data / "hub_cache" / "p1", "P")
    os.mkfifo(folder / "layouts" / "Pipe.json")               # opening it would wait
    with open(os.path.join(os.fsencode(folder), b"docs", b"Pr\xfcfstand.md"), "wb"):
        pass
    code, text = run(data)
    said = _about(text, "P")
    assert "docs/Pr�fstand.md" in said
    assert "layouts/Pipe.json cannot be read: it is not a file" in said


# -- the command line ----------------------------------------------------------------------

def test_migrate_alone_changes_nothing_and_says_so(lab, tmp_path, monkeypatch, capsys):
    data, _else_where = lab
    monkeypatch.setattr("ferrodac.datafolder.default_data_folder", lambda: str(data))
    before = _snapshot(tmp_path / "world")
    assert migrate.main(["--migrate"]) == 0
    assert _snapshot(tmp_path / "world") == before
    said = capsys.readouterr().out
    assert "Nothing was changed." in said and "--migrate --dry-run" in said
    monkeypatch.setattr(sys, "stdout", None)                  # the Windows build
    assert migrate.main(["--migrate"]) == 0
    [note] = data.glob("ferroDAC-1.5.0-preview-*.txt")
    assert "--migrate --dry-run" in note.read_text(encoding="utf-8")
    assert migrate.main(["--migrate", "--dry-run", "--out", str(note)]) == 1   # replaced
    assert "Please see to this" in note.read_text(encoding="utf-8")


@pytest.mark.parametrize("args", [
    ["--dry-run"], ["--migrate", "--dry"], ["--migrate", "--dry-run", "extra"],
    ["--migrate", "--dry-run", "--out"], ["--migrate", "--dry-run", "--out", "."],
    ["--migrate", "--dry-run", "--out", "no/such/folder/x.txt"],
    ["--migrate", "--dry-run", "--out", "projects.json"]])
def test_a_wrong_command_line_is_exit_code_2(lab, monkeypatch, args, capsys):
    data, _else_where = lab
    monkeypatch.setattr("ferrodac.datafolder.default_data_folder", lambda: str(data))
    monkeypatch.chdir(data)
    before = _snapshot(data)
    with pytest.raises(SystemExit) as exc:
        migrate.main(args)
    assert exc.value.code == 2 and capsys.readouterr().err
    assert _snapshot(data) == before


def test_an_earlier_report_is_replaced(tmp_path, gitconfig, run):
    run(tmp_path / "data")
    _project(tmp_path / "data" / "hub_cache" / "p1", "P")
    assert "Projects (1)" in run(tmp_path / "data")[1]


@pytest.mark.parametrize("start", [["main.py"], ["-m", "ferrodac"]])
def test_it_starts_without_the_app(tmp_path, start):
    """Both ways to start ferroDAC reach it before the app is imported, and it finds the
    folder the app uses: there is one definition."""
    home = tmp_path / "home"
    home.mkdir()
    out = tmp_path / "report.txt"
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "XDG_CONFIG_HOME": str(home / "xdg"), "QT_QPA_PLATFORM": "none such",
           "PYTHONPATH": os.pathsep.join([_ROOT, os.environ.get("PYTHONPATH", "")])}
    env.pop("PYTHONSTARTUP", None)
    r = subprocess.run([sys.executable, "-X", "importtime", *start, "--migrate", "--dry-run",
                        "--out", str(out)], cwd=_ROOT, env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=120)
    assert r.returncode in (0, 1) and str(out) in r.stdout, r.stderr[-2000:]
    assert out.read_text(encoding="utf-8").startswith(migrate.TITLE)
    imported = {ln.rpartition("|")[2].strip() for ln in r.stderr.splitlines()}
    assert "ferrodac.migrate" in imported and "ferrodac.ui.app" not in imported
    from ferrodac import datafolder
    from ferrodac.ui import app
    assert app.default_data_folder is datafolder.default_data_folder
