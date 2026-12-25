"""The hub stores projects as real, mountable project FOLDERS (DESIGN §8.1).

A hub project is a shared experiment index — same reliable/LWW/tombstoned model
as tags — but persisted as the exact same folder layout a local project uses
(project.json, layouts/, sources.json), written by ferrodac.core.projects. So the
hub's projects dir is mountable and a project opens as-if-local. This pins that:
publish writes a real folder, a fresh hub reloads from the folders, LWW + delete
work, and the folder round-trips through the local Project class.
"""

import gc
import os
import tempfile

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from google.protobuf import json_format                      # noqa: E402
from ferrodac_contract.v1 import data_plane_pb2 as pb       # noqa: E402
from hub.core import Hub                                     # noqa: E402
from ferrodac.core.projects import Project, is_project       # noqa: E402


def _rec(pid, name, version=1, **kw):
    p = pb.Project(id=pid, name=name, version=version)
    for k, v in kw.items():
        if k == "sources":
            p.sources.extend(v)
        elif k == "windows":
            for w in v:
                p.windows.add(name=w[0], t0=w[1], t1=w[2])
        elif k == "layouts":
            for ln, blob in v.items():
                p.layouts[ln] = blob
        else:
            setattr(p, k, v)
    return p


def test_hub_writes_mountable_project_folder():
    d = tempfile.mkdtemp()
    h = Hub(projects_dir=d)
    assert h.publish_project(_rec(
        "p1", "Bakeout study", version=1,
        sources=["mg/ch1", "psu/v"],
        windows=[("ramp", 1000.0, 1600.0)],
        layouts={"overview": '{"layout": {"panels": [{"id": "a"}]}}'}))

    # it's a REAL project folder — openable by the local Project class (mountable)
    folder = os.path.join(d, "p1")
    assert is_project(folder)
    local = Project(folder)
    assert local.id == "p1" and local.name == "Bakeout study"
    assert local.source_keys() == {"mg/ch1", "psu/v"}
    assert [w["name"] for w in local.windows()] == ["ramp"]
    assert local.layouts() == ["overview"] and local.layout_panels("overview") == 1


def test_hub_reloads_projects_from_folders():
    d = tempfile.mkdtemp()
    Hub(projects_dir=d).publish_project(_rec("p1", "Exp 1", version=1,
                                             sources=["a/b"]))
    # a fresh hub (restart) rebuilds its cache by SCANNING the folders
    h2 = Hub(projects_dir=d)
    snap = {p.id: p for p in h2.project_snapshot()}
    assert set(snap) == {"p1"} and snap["p1"].name == "Exp 1"
    assert list(snap["p1"].sources) == ["a/b"]


def test_hub_project_lww_and_delete():
    d = tempfile.mkdtemp()
    h = Hub(projects_dir=d)
    h.publish_project(_rec("p1", "v1", version=1))
    h.publish_project(_rec("p1", "v2", version=2))                 # LWW edit wins
    assert not h.publish_project(_rec("p1", "stale", version=1))   # older → rejected
    assert Hub(projects_dir=d).project_snapshot()[0].name == "v2"

    # delete removes the folder; a reloaded hub no longer has it
    h.delete_project("p1", version=2)
    assert not is_project(os.path.join(d, "p1"))
    assert Hub(projects_dir=d).project_snapshot() == []


def test_local_project_round_trips_through_hub():
    """A project authored locally, published to the hub, comes back identical —
    same id/name/lens/bookmarks (the share-to-hub path serialises a folder)."""
    src = Project.create(os.path.join(tempfile.mkdtemp(), "exp"), "Round trip")
    src.set_sources([{"key": "x/y"}])
    src.add_window("interesting", 5.0, 9.0)
    rec = src.to_record()

    d = tempfile.mkdtemp()
    Hub(projects_dir=d).publish_project(json_format.ParseDict(rec, pb.Project()))
    back = Project(os.path.join(d, src.id))
    assert back.name == "Round trip" and back.source_keys() == {"x/y"}
    assert [(w["name"], w["t0"], w["t1"]) for w in back.windows()] == [("interesting", 5.0, 9.0)]


def test_campaign_span_round_trips_through_hub():
    """The campaign span (DESIGN §8.3) rides the record: a finished span comes back
    exactly; an open one travels as span_t1 = 0 and lands as 'open' (None)."""
    src = Project.create(os.path.join(tempfile.mkdtemp(), "exp"), "Campaign")
    src.set_span(1700000000.0, 1700003600.0)
    d = tempfile.mkdtemp()
    hub = Hub(projects_dir=d)
    hub.publish_project(json_format.ParseDict(src.to_record(), pb.Project()))
    assert Project(os.path.join(d, src.id)).span == (1700000000.0, 1700003600.0)
    src.set_span(1700000000.0)                                  # reopened
    hub.publish_project(json_format.ParseDict(dict(src.to_record(), version=2), pb.Project()))
    assert Project(os.path.join(d, src.id)).span == (1700000000.0, None)
    # the hub reloads it from the folder with the span intact
    again = Hub(projects_dir=d)
    rec = again.project_snapshot()[0]
    assert (rec.span_t0, rec.span_t1) == (1700000000.0, 0.0)


def test_no_dir_is_in_memory_only():
    h = Hub()                                    # no projects_dir configured
    assert h.publish_project(_rec("x", "ram", version=1))
    assert len(h.project_snapshot()) == 1        # works in RAM, just not persisted


def test_gitea_provision_returns_credential_free_url_and_token_rides_separately():
    """The provisioner ensures the org+repo and returns a CREDENTIAL-FREE public URL
    (the record); the token rides only via credentials() (the leak fix — the admin
    token used to be baked into the URL and fanned out / zipped)."""
    import urllib.error
    from hub.gitea import GiteaProvisioner
    g = GiteaProvisioner("http://gitea:3000", "tok123", org="ferrodac", user="ferrodac",
                         public_url="https://git.example.com")
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path.startswith("/repos/"):
            raise urllib.error.HTTPError(path, 404, "nf", None, None)
        return 201, {}

    g._api = fake_api
    url = g.provision("proj-1")
    assert ("POST", "/orgs", {"username": "ferrodac"}) in calls
    assert ("POST", "/orgs/ferrodac/repos",
            {"name": "proj-1", "private": True, "auto_init": False}) in calls
    assert url == "https://git.example.com/ferrodac/proj-1.git"   # NO token in the URL
    assert "tok123" not in url
    # the token is reachable only via the separate credential accessor
    curl, user, token = g.credentials("proj-1")
    assert curl == url and user == "ferrodac" and token == "tok123"


def test_gitea_provision_is_defensive():
    from hub.gitea import GiteaProvisioner
    g = GiteaProvisioner("http://gitea:3000", "t")

    def boom(*a, **k):
        raise RuntimeError("gitea down")

    g._api = boom
    assert g.provision("x") == ""          # any failure → "" (hub leaves git_remote unset)



def test_gitea_repo_path_quotes_the_name_fully():
    """The repo name is ONE path segment of the admin-token API: a '/' in it must be
    percent-encoded, never left to address another API path (quote's default
    safe='/' used to keep it)."""
    import urllib.error
    from hub.gitea import GiteaProvisioner
    g = GiteaProvisioner("http://gitea:3000", "t", org="ferrodac")
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path))
        raise urllib.error.HTTPError(path, 404, "nf", None, None)

    g._api = fake_api
    assert g.repo_exists("a/b") is False
    assert calls == [("GET", "/repos/ferrodac/a%2Fb")]


def test_gitea_provision_refuses_unsafe_names(caplog):
    """provision() only ever creates repos for a safe wire id within Gitea's
    100-char repo-name limit; anything else returns "" without touching the API."""
    import logging
    from hub.gitea import GiteaProvisioner
    g = GiteaProvisioner("http://gitea:3000", "t")
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        return 201, {}

    g._api = fake_api
    with caplog.at_level(logging.WARNING, logger="hub.gitea"):
        assert g.provision("../admin") == ""
        assert g.provision("a" * 101) == ""
    assert calls == []                              # refused before any API call
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
    # the boundary itself is still provisioned
    assert g.provision("a" * 100).endswith("/ferrodac/" + "a" * 100 + ".git")
    assert calls

class _FakeGitea:
    def __init__(self):
        self.calls = []

    def provision(self, pid):
        self.calls.append(pid)
        return f"https://git/{pid}.git"             # credential-free (the record)

    def credentials(self, pid):
        return f"https://git/{pid}.git", "u", "TOKEN"


def _publish_rpc(svc, rec):
    """One PublishProject RPC through a ProjectsServicer (the only path that
    provisions)."""
    import asyncio
    return asyncio.run(svc.PublishProject(pb.PublishProjectRequest(project=rec), None))


def test_hub_provisions_git_remote_once(tmp_path):
    """The transparent dial: a project with no remote gets a CREDENTIAL-FREE remote
    provisioned (once); the token is never in the fanned-out record."""
    from hub.service import ProjectsServicer
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=_FakeGitea())
    svc = ProjectsServicer(hub)
    assert _publish_rpc(svc, _rec("P1", "Proj", version=1)).detail == ""
    assert hub._projects["P1"].git_remote == "https://git/P1.git"
    assert "TOKEN" not in hub._projects["P1"].git_remote
    rec2 = _rec("P1", "Proj", version=2)
    rec2.git_remote = "https://git/P1.git"          # already carries a remote
    assert _publish_rpc(svc, rec2).detail == ""
    assert hub.gitea.calls == ["P1"]                # provisioned exactly once


def test_hub_git_credential_only_for_known_provisioned_projects(tmp_path):
    """GetGitCredential hands out the ephemeral token only for a project we know and
    that carries a provisioned remote — never for an unknown/native/deleted one."""
    from hub.service import ProjectsServicer
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=_FakeGitea())
    _publish_rpc(ProjectsServicer(hub), _rec("P1", "Proj", version=1))
    assert hub.git_credential("P1") == ("https://git/P1.git", "u", "TOKEN")
    assert hub.git_credential("unknown") is None    # not a known project
    # a native-dial hub (no gitea) never hands out a credential
    hub2 = Hub(projects_dir=str(tmp_path / "q"), gitea=None)
    _publish_rpc(ProjectsServicer(hub2), _rec("P2", "Proj", version=1))
    assert hub2.git_credential("P2") is None


def test_hub_publish_project_does_no_network(tmp_path):
    """Hub.publish_project is a pure merge/persist on the event loop: it never calls
    Gitea (a provision is up to 3 blocking HTTP requests; it used to run here, ON the
    loop, whenever the off-loop attempt in the RPC had come back empty)."""
    gitea = _FakeGitea()
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=gitea)
    assert hub.publish_project(_rec("P1", "Proj", version=1))
    assert gitea.calls == []
    assert hub._projects["P1"].git_remote == ""


def test_publish_provisions_once_off_loop_on_failure(tmp_path):
    """A failed provision ("" back) is tried ONCE per publish, on the hub's own
    Gitea pool thread — never retried on the event loop (or the default executor,
    which the Store servicer shares)."""
    import threading
    from hub.service import ProjectsServicer

    class FailingGitea(_FakeGitea):
        def provision(self, pid):
            self.calls.append(threading.current_thread().name)
            return ""

    gitea = FailingGitea()
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=gitea)
    ack = _publish_rpc(ProjectsServicer(hub), _rec("P1", "Proj", version=1))
    assert ack.ok and ack.detail == ""
    assert len(gitea.calls) == 1, gitea.calls
    assert gitea.calls[0].startswith("hub-gitea"), gitea.calls
    assert hub._projects["P1"].git_remote == ""         # stored without a remote


def test_publish_returns_within_deadline_and_attaches_remote_later(tmp_path, monkeypatch):
    """A slow Gitea bounds the RPC at PROVISION_DEADLINE_S and never stalls the event
    loop; the URL lands later on the stored record (persisted + fanned out as UPDATED
    at the SAME version, which clients accept).

    A stall of the loop is measured up to three times: a hub that blocks it does so
    every time (for the 0.2 s deadline at least), a CI machine that stands still for a
    moment does not (0.40 s on a Windows runner, 2026-12-24)."""
    stalls: list = []
    while len(stalls) < 3 and (not stalls or stalls[-1] >= 0.1):
        stalls.append(_publish_against_a_slow_gitea(tmp_path / f"try{len(stalls)}",
                                                    monkeypatch))
    assert stalls[-1] < 0.1, stalls                     # the loop never stalled


def _publish_against_a_slow_gitea(tmp_path, monkeypatch) -> float:
    """The test above, once; returns the longest pause of the event loop meanwhile."""
    import asyncio
    import threading
    import time
    import hub.core as core
    from hub.service import ProjectsServicer
    monkeypatch.setattr(core, "PROVISION_DEADLINE_S", 0.2)
    release = threading.Event()

    class SlowGitea(_FakeGitea):
        def provision(self, pid):
            self.calls.append(pid)
            release.wait(2.0)                           # safety bound for a broken hub
            return f"https://git/{pid}.git"

    gitea = SlowGitea()
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=gitea)
    svc = ProjectsServicer(hub)
    gaps: list = []

    async def run():
        q: asyncio.Queue = asyncio.Queue()
        hub.add_project_watcher(q)
        running = True

        async def ticker():
            last = time.monotonic()
            while running:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        tick = asyncio.create_task(ticker())
        await asyncio.sleep(0.03)
        t0 = time.monotonic()
        try:
            ack = await svc.PublishProject(
                pb.PublishProjectRequest(project=_rec("P1", "Proj", version=1)), None)
            elapsed = time.monotonic() - t0
            stored_remote = hub._projects["P1"].git_remote
        finally:
            running = False
            await tick
        assert ack.ok
        # the deadline is 0.2 s, and Gitea answers only after `release` below: the
        # RPC returning at all shows it did not wait. 1.5 s leaves room for a busy
        # Windows runner (0.59 s seen, 2026-12-17)
        assert elapsed < 1.5, elapsed
        assert stored_remote == ""                      # published without a remote
        first = await asyncio.wait_for(q.get(), 1.0)
        assert first.type == pb.ProjectEvent.ADDED and first.project.git_remote == ""

        release.set()                                   # Gitea answers late
        ev = await asyncio.wait_for(q.get(), 2.0)
        assert ev.type == pb.ProjectEvent.UPDATED
        assert ev.project.git_remote == "https://git/P1.git"
        assert ev.project.version == 1                  # same version: no LWW bump

    # the stall check is about PublishProject blocking the loop, not a garbage
    # collection pause landing in its window (0.13-0.27 s on Windows CI late in
    # the suite): collect first, then keep the collector off while it runs.
    # Restore the collector's state, never force it on: once the qapp fixture has
    # run, automatic collection is OFF for the session (install_gui_thread_gc), and
    # turning it back on let collections run on worker threads and free QObjects
    # there: the suite then SIGSEGVed at random later tests (2026-12-16).
    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        asyncio.run(run())
    finally:
        if was_enabled:
            gc.enable()
    assert gitea.calls == ["P1"]
    assert hub._projects["P1"].git_remote == "https://git/P1.git"
    assert Project(str(tmp_path / "p" / "P1")).git_remote == "https://git/P1.git"
    return max(gaps)


def test_the_deadline_test_leaves_automatic_gc_off_when_it_found_it_off(tmp_path,
                                                                       monkeypatch):
    """Regression (2026-12-16): the deadline test above pauses the collector while
    it measures loop stalls, and it switched it back ON unconditionally. In a full
    run the qapp fixture has switched automatic collection off for the session, so
    from that test on collections ran on worker threads, freed QObjects there, and
    the process SIGSEGVed at random later tests. It must restore what it found."""
    was = gc.isenabled()
    gc.disable()
    try:
        test_publish_returns_within_deadline_and_attaches_remote_later(tmp_path,
                                                                       monkeypatch)
        assert not gc.isenabled()
    finally:
        if was:
            gc.enable()


def test_publish_inherits_stored_remote_without_provisioning(tmp_path):
    """A re-publish lacking a remote (a client replaying its record before the
    provisioned URL reached it) inherits the stored remote — no second provision."""
    from hub.service import ProjectsServicer
    gitea = _FakeGitea()
    hub = Hub(projects_dir=str(tmp_path / "p"), gitea=gitea)
    svc = ProjectsServicer(hub)
    _publish_rpc(svc, _rec("P1", "Proj", version=1))
    assert gitea.calls == ["P1"]
    assert _publish_rpc(svc, _rec("P1", "Renamed", version=2)).detail == ""
    assert hub._projects["P1"].git_remote == "https://git/P1.git"
    assert hub._projects["P1"].name == "Renamed"
    assert Project(str(tmp_path / "p" / "P1")).git_remote == "https://git/P1.git"
    assert gitea.calls == ["P1"]                        # unchanged


def test_gitea_circuit_breaker_skips_calls_after_failure():
    """After a failed provision the provisioner stops calling Gitea for a while:
    a second provision inside the window returns "" with no API call."""
    import time
    from hub.gitea import GiteaProvisioner
    g = GiteaProvisioner("http://gitea:3000", "t")
    calls = []

    def boom(method, path, body=None):
        calls.append((method, path))
        raise OSError("gitea down")

    g._api = boom
    assert g.provision("a") == ""
    n = len(calls)
    assert n >= 1
    assert g.provision("b") == ""                      # inside the window
    assert len(calls) == n                             # no _api call at all
    assert 0 < g._fail_until - time.monotonic() <= 60.0


def test_publish_blanks_unsafe_git_remote(tmp_path):
    """PublishProject only stores a network git remote (http(s)/ssh/scp-like): an
    option, <helper>:: or local-path remote from any client is blanked before it is
    stored or fanned out — and with Gitea on, the blank is provisioned instead."""
    import asyncio
    from hub.service import ProjectsServicer

    def publish(svc, pid, remote):
        rec = _rec(pid, "Proj", version=1, git_remote=remote)
        ack = asyncio.run(svc.PublishProject(pb.PublishProjectRequest(project=rec), None))
        assert ack.ok
        return svc.hub._projects[pid].git_remote

    native = ProjectsServicer(Hub(projects_dir=str(tmp_path / "n"), gitea=None))
    assert publish(native, "A", "ext::sh -c touch% /tmp/pwned") == ""
    assert publish(native, "B", "--upload-pack=touch /tmp/pwned") == ""
    assert publish(native, "C", "/srv/nas/r.git") == ""          # local: never shared
    assert publish(native, "D", "git://h/o/r.git") == ""
    assert publish(native, "G", "ssh://%2DoProxyCommand=x/y") == ""  # git decodes it
    assert publish(native, "H", "ssh://%5B-oProxyCommand=x%5D/y") == ""  # ...and unbrackets
    assert publish(native, "E", "https://github.com/o/r.git") == \
        "https://github.com/o/r.git"                             # a network remote stays
    assert publish(native, "F", "git@github.com:o/r.git") == "git@github.com:o/r.git"
    assert Project(os.path.join(str(tmp_path / "n"), "A")).git_remote == ""

    gitea = _FakeGitea()
    provisioned = ProjectsServicer(Hub(projects_dir=str(tmp_path / "g"), gitea=gitea))
    assert publish(provisioned, "P1", "ext::sh -c x") == "https://git/P1.git"
    assert publish(provisioned, "P2", "https://h/o/r.git") == "https://h/o/r.git"
    assert gitea.calls == ["P1"]                                 # kept remote: no provision
