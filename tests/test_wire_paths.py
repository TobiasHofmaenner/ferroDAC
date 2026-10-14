"""Wire ids never become filesystem paths unchecked (HY-1).

A project id or doc id arrives over gRPC from any peer. Before this fix the hub
joined it straight into ``projects_dir`` (write, rmtree, backup mirror, zip), the
client into its hub cache, and the docs relay only confined a doc to the WHOLE
projects dir. One validator (``ferrodac.core.wirecheck.is_safe_id``) plus a
per-boundary ``contained()`` check now gate every one of those joins.
"""

import asyncio
import os
import uuid

import pytest

from ferrodac.core.wirecheck import contained, is_safe_id

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from ferrodac_contract.v1 import data_plane_pb2 as pb  # noqa: E402


def _symlink_or_skip(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):              # e.g. Windows without the privilege
        pytest.skip("symlinks unavailable here")


def _tree(root):
    """Every path under `root` (files and dirs), relative — a cheap 'what exists' probe."""
    out = set()
    for cur, dirs, files in os.walk(root):
        for n in dirs + files:
            out.add(os.path.relpath(os.path.join(cur, n), root))
    return out


def test_is_safe_id_accepts_real_ids_rejects_paths():
    for ok in (str(uuid.uuid4()), uuid.uuid4().hex, "p1", "proj-1", "P1", "a_b",
               "x" * 128):
        assert is_safe_id(ok), ok
    for bad in ("", ".", "..", "../x", "/abs", "a/b", "a\\b", "C:x", "-x", "_x",
                "a b", "x" * 129, "p1\n", "p1\x00", "é", None, 7):
        assert not is_safe_id(bad), repr(bad)


def test_contained_refuses_escape_and_symlink(tmp_path):
    base = tmp_path / "base"
    (base / "child").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    assert contained(str(base), "child") == os.path.realpath(str(base / "child"))
    assert contained(str(base), "new", "file.md") == \
        os.path.realpath(str(base / "new" / "file.md"))     # need not exist yet
    assert contained(str(base), "..", "x") is None              # parent escape
    assert contained(str(base), "../outside") is None
    assert contained(str(base), str(outside)) is None           # absolute part wins the join
    assert contained(str(base)) is None                         # base itself is not INSIDE
    assert contained(str(base), ".") is None
    assert contained(str(base), "a\x00b") is None               # NUL → refused, not raised
    _symlink_or_skip(str(outside), str(base / "link"))
    assert contained(str(base), "link") is None                 # symlink out of base
    assert contained(str(base), "link", "f") is None


def test_hub_refuses_traversing_project_ids(tmp_path):
    from hub.core import Hub
    projects, backup = tmp_path / "projects", tmp_path / "backup"
    projects.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("precious")
    hub = Hub(projects_dir=str(projects), backup_dir=str(backup))

    assert hub.publish_project(pb.Project(id="../evil", name="x", version=1)) is False
    assert hub.publish_project(pb.Project(id=str(tmp_path / "abs"), name="x",
                                          version=1)) is False
    assert hub.delete_project("../victim", version=5) is False
    assert (victim / "keep.txt").read_text() == "precious"      # sibling survives
    assert hub.project_snapshot() == []                         # nothing was accepted
    hub.flush_backups()
    # nothing was created outside the hub-owned dirs, and nothing inside them either
    assert set(os.listdir(tmp_path)) <= {"projects", "backup", "victim"}
    assert os.listdir(victim) == ["keep.txt"]
    assert _tree(projects) == set()                             # no folder for a bad id
    assert not backup.exists() or _tree(backup) == set()        # no backup queued

    # a legit id still works end-to-end (and lands INSIDE projects_dir)
    assert hub.publish_project(pb.Project(id="p1", name="ok", version=1)) is True
    assert os.path.isfile(projects / "p1" / "project.json")


def test_hub_skips_unsafe_ids_on_load(tmp_path):
    import json
    from hub.core import Hub
    projects = tmp_path / "projects"
    for folder, pid in (("good", "p1"), ("bad", "../evil")):
        (projects / folder).mkdir(parents=True)
        (projects / folder / "project.json").write_text(json.dumps({"id": pid, "name": "n"}))
    assert sorted(p.id for p in Hub(projects_dir=str(projects)).project_snapshot()) == ["p1"]


def test_doc_paths_confined_to_project_docs(tmp_path):
    from hub.core import Hub
    projects = tmp_path / "projects"
    projects.mkdir()
    hub = Hub(projects_dir=str(projects))
    for bad in ("p1::../project.json", "p1::../../p2/layouts/x.json", "../x::a.md",
                "p1::README.md.ycrdt", "p1::README.md.tmp", "p1::.hidden.md",
                "p1::sub/.git/config", "p1::/etc/passwd", "p1::a\\b.md", "p1::a\x00.md",
                "p1::..", "p1::.", "p1::", "::a.md", "p1", "p 1::a.md"):
        assert hub._doc_paths(bad) == (None, None), repr(bad)
    docs = os.path.realpath(str(projects / "p1" / "docs"))
    md, blob = hub._doc_paths("p1::README.md")
    assert md == os.path.join(docs, "README.md") and blob == md + ".ycrdt"
    md, blob = hub._doc_paths("p1::sub/notes.md")
    assert md == os.path.join(docs, "sub", "notes.md") and blob == md + ".ycrdt"
    # a symlink inside docs/ that points out of it is refused, not followed
    (tmp_path / "elsewhere").mkdir()
    os.makedirs(docs)
    _symlink_or_skip(str(tmp_path / "elsewhere"), os.path.join(docs, "link"))
    assert hub._doc_paths("p1::link/x.md") == (None, None)


class _AbortError(Exception):
    pass


class _Ctx:
    """A grpc.aio context stand-in whose abort raises (as the real one does)."""

    def __init__(self):
        self.code = None

    async def abort(self, code, detail=""):
        self.code = code
        raise _AbortError(detail)


def test_backup_rpcs_refuse_unknown_or_unsafe_ids(tmp_path, monkeypatch):
    import grpc
    from hub.backup import MARKER, ProjectBackup
    from hub.core import Hub
    from hub.service import BackupServicer
    projects, backup = tmp_path / "projects", tmp_path / "backup"
    projects.mkdir()
    backup.mkdir()
    hub = Hub(projects_dir=str(projects), backup_dir=str(backup))
    hub.publish_project(pb.Project(id="p2", name="gone", version=1))
    hub.delete_project("p2", version=2)                          # a tombstone is not live
    svc = BackupServicer(hub)

    async def drain(gen):
        return [c async for c in gen]

    mkdtemp_calls = []
    import tempfile
    real_mkdtemp = tempfile.mkdtemp
    monkeypatch.setattr(tempfile, "mkdtemp",
                        lambda *a, **k: mkdtemp_calls.append(1) or real_mkdtemp(*a, **k))

    async def run():
        for pid in ("../x", "p9", "p2"):                         # unsafe, unknown, deleted
            r = await svc.SetProjectBackup(
                pb.SetBackupRequest(project_id=pid, folder="dest"), None)
            assert r.ok is False and r.detail == "Unknown project.", pid
        g = await svc.GetProjectBackup(pb.GetBackupRequest(project_id="../x"), None)
        assert g.ok is False
        ctx = _Ctx()
        with pytest.raises(_AbortError):
            await drain(svc.DownloadProject(pb.DownloadRequest(project_id="../x"), ctx))
        assert ctx.code == grpc.StatusCode.NOT_FOUND

    asyncio.run(run())
    assert mkdtemp_calls == []                                   # aborted before mkdtemp
    assert _tree(backup) == set()                                # no marker, no folder

    b = ProjectBackup(str(projects), str(backup))
    (tmp_path / "x").mkdir()                                     # a real dir the id points at
    (tmp_path / "x" / "secret.txt").write_text("s")
    assert b.mirror("../x") is False
    assert b.make_zip("../x", str(tmp_path / "out.zip")) is None
    assert not (tmp_path / "out.zip").exists()
    assert b.set_folder("../x", "n", "dest")["ok"] is False
    assert b.dest_for("../x") is None and b.last_backup("../x") == ""
    assert _tree(backup) == set()
    assert os.listdir(tmp_path / "x") == ["secret.txt"]          # no marker planted there
    assert not any(MARKER in p for p in _tree(tmp_path))


class _FakeGitea:
    org = "o"

    def __init__(self):
        self.calls = []

    def provision(self, pid):
        self.calls.append(pid)
        return f"https://git/{pid}.git"

    def credentials(self, pid):
        return f"https://git/{pid}.git", "u", "T"


def test_publish_rpc_rejects_unsafe_id_before_gitea(tmp_path):
    from hub.core import Hub
    from hub.service import ProjectsServicer
    gitea = _FakeGitea()
    svc = ProjectsServicer(Hub(projects_dir=str(tmp_path / "projects"), gitea=gitea))

    async def run():
        r = await svc.PublishProject(pb.PublishProjectRequest(
            project=pb.Project(id="../evil", name="x", version=1)), None)
        assert r.ok is False and r.detail == "invalid project id"
        d = await svc.DeleteProject(pb.DeleteProjectRequest(id="../evil", version=1), None)
        assert d.ok is False and d.detail == "invalid project id"

    asyncio.run(run())
    assert gitea.calls == []
