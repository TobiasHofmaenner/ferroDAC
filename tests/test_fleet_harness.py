"""The mixed-fleet harness itself (tests/harness/fleet.py, fleet_bench.py; PR 16), Qt-free,
so every CI job checks it even where the fleet tests do not run: the file-backed hub
behaves like the suite's project hub, a pinned release is extracted by commit and
stamped like a release build (or the test says how to get it), and a bench's state
is read back as the arrangement it shows."""

import json
import os
import subprocess

import pytest

from tests.harness import fleet
from tests.harness.fleet_bench import PID, FileHub

TWO_BENCH = os.path.join(os.path.dirname(__file__), "data", "arrangement_two_bench.json")


def _rec(version, title="Pressure"):
    return {"id": PID, "name": "Shared", "version": version, "deleted": False,
            "layouts": {"Main": json.dumps({"layout": {"panels": [
                {"id": "chart-1", "kind": "chart", "title": title}]}})}}


def test_the_file_hub_takes_a_newer_version_and_fans_it_out_to_connected_benches(
        tmp_path):
    """As the suite's _ProjectsHub: a publish is taken only when its version is
    higher; a taken record is queued for every connected bench, the sender
    included, until its next delivery; every publish is logged, taken or not."""
    hub = FileHub(str(tmp_path))
    hub.set_connected("A", True)
    hub.set_connected("B", True)
    assert hub.take(_rec(1), "A")
    assert not hub.take(_rec(1, "Stale"), "B")              # the same version: refused
    hub.set_connected("B", False)                           # B drops off the link
    assert hub.take(_rec(2, "Newer"), "A")
    assert [r["version"] for r in hub.pop("A")] == [1, 2]  # the echo included
    assert hub.pop("A") == []
    assert [r["version"] for r in hub.pop("B")] == [1]     # nothing while offline
    assert hub.record()["version"] == 2
    assert [(p["bench"], p["version"], p["taken"]) for p in hub.published()] == \
        [("A", 1, True), ("B", 1, False), ("A", 2, True)]
    assert len(hub.published("B")) == 1
    assert FileHub(str(tmp_path)).record()["version"] == 2  # another process sees it


def _git_ok():
    try:
        return subprocess.run(["git", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


def test_a_release_that_is_not_in_the_clone_says_how_to_get_it(tmp_path, monkeypatch):
    monkeypatch.setitem(fleet.RELEASES, "9.9.9", "0" * 40)
    monkeypatch.delenv("FERRODAC_FLEET_9_9_9", raising=False)
    with pytest.raises(fleet.Unavailable, match=r"git fetch --depth=1 origin tag v9\.9\.9"):
        fleet.source("9.9.9", tmp_path)
    assert "FERRODAC_FLEET_9_9_9" in fleet.available("9.9.9")


def test_a_release_tree_can_be_given_instead(tmp_path, monkeypatch):
    monkeypatch.setenv("FERRODAC_FLEET_1_4_2", str(tmp_path))
    with pytest.raises(fleet.Unavailable, match="holds no ferroDAC tree"):
        fleet.source("1.4.2", tmp_path / "cache")
    (tmp_path / "ferrodac" / "ui").mkdir(parents=True)
    (tmp_path / "ferrodac" / "ui" / "app.py").write_text("")
    assert fleet.source("1.4.2", tmp_path / "cache") == tmp_path


@pytest.mark.skipif(not _git_ok(), reason="git is not installed")
def test_a_pinned_release_is_extracted_by_commit_and_stamped(tmp_path, monkeypatch):
    """The tree of the pinned commit (not whatever the tag names now), with its
    version stamped as a release build stamps it; extracted once per cache."""
    monkeypatch.delenv("FERRODAC_FLEET_1_4_2", raising=False)
    try:
        root = fleet.source("1.4.2", tmp_path)
    except fleet.Unavailable as exc:                # a shallow clone: no tags
        pytest.skip(str(exc))
    assert root.parent == tmp_path and fleet.RELEASES["1.4.2"][:12] in root.name
    init = (root / "ferrodac" / "__init__.py").read_text(encoding="utf-8")
    assert '__version__ = "1.4.2"' in init
    assert (root / "server" / "gen").is_dir()
    assert not (root / "tests").exists()             # the app only, not its tests
    assert fleet.source("1.4.2", tmp_path) == root   # once
    assert (root / ".fleet-complete").read_text() == fleet.RELEASES["1.4.2"]


def test_the_current_bench_is_this_checkout_unless_another_tree_is_named(monkeypatch):
    monkeypatch.delenv("FERRODAC_FLEET_CURRENT", raising=False)
    assert fleet.source(fleet.CURRENT) == fleet.ROOT
    monkeypatch.setenv("FERRODAC_FLEET_CURRENT", "/somewhere/else")
    assert str(fleet.source(fleet.CURRENT)) == os.path.normpath("/somewhere/else")


def test_a_benchs_state_reads_back_as_the_arrangement_it_shows():
    """``shown`` decodes Qt's state of the workspace and the group boxes with this
    checkout's decoder and fits it to the panels: the real 1.4.2 files of the
    two-bench run read as the tree the decoder gives them."""
    from ferrodac.core import arrangement as A
    with open(TWO_BENCH, encoding="utf-8") as fh:
        pair = json.load(fh)["benches"]["A"]
    state = {"session": {"dock": {"workspace": pair["working"]["dock"]["workspace"]},
                         "layout": pair["working"]["layout"]}}
    rows = A.panel_rows_of(pair["working"]["layout"])
    want = A.fit(A.tree_from_session(pair["working"])[0], rows)
    assert fleet.shown(state) == want
    assert fleet.rows(state) == rows
    assert fleet.max_points(fleet.shown(state), want) == 0.0
    assert fleet.titles(state)["chart-2"] == "Pressure (mbar)"


def test_the_opt_in_harnesses_run_when_asked_for_and_never_on_windows():
    """``-m`` naming the marker, or its variable at 1, runs it; anything else skips
    it, saying how to run it; on Windows it is skipped whatever was asked, saying
    why (tests/harness/optin.py)."""
    from tests.harness import optin
    for marker, env in (("fleet", "FERRODAC_FLEET"), ("fidelity", "FERRODAC_FIDELITY")):
        assert optin.skip_reason(marker, marker, {}, "linux") == ""
        assert optin.skip_reason(marker, "fleet or fidelity", {}, "darwin") == ""
        assert optin.skip_reason(marker, "", {env: "1"}, "linux") == ""
        assert optin.skip_reason(marker, "ui", {}, "linux") == f"opt-in: -m {marker} or {env}=1"
        assert optin.skip_reason(marker, "ui", {env: "0"}, "linux")
        for asked in (marker, ""):
            why = optin.skip_reason(marker, asked, {env: "1"}, "win32")
            assert "not on Windows" in why and "select()" in why
    assert optin.skip_reason("fleet", "fleetwood", {}, "linux")     # a word, not a part


def test_the_publish_stub_notes_what_it_sent_and_logs_what_it_could_not(tmp_path):
    """``fleet_bench.hub_publish``, the benches' ``HubClient.publish_project``: with
    the link up the record goes to the hub through the wire conversion and the
    client notes its version in ``_project_sent``, as the real method does (so the
    echo of an earlier publish is not published again); with the link down the hub
    logs it as unsent and nothing is noted; 1.4.0's client has no
    ``_project_sent``."""
    import types

    from tests.harness import fleet_bench
    hub = FileHub(str(tmp_path))
    bench = types.SimpleNamespace(name="A", online=True, hub=hub)
    client = types.SimpleNamespace(_project_sent={})
    publish = fleet_bench.hub_publish(bench, client)
    publish({**_rec(3), "sources": [], "windows": [], "git_remote": ""})
    assert client._project_sent == {PID: 3}
    assert hub.record()["version"] == 3
    bench.online = False
    publish({**_rec(4), "sources": [], "windows": [], "git_remote": ""})
    assert client._project_sent == {PID: 3}                # not handed over
    assert hub.record()["version"] == 3
    assert [(p["version"], p["taken"]) for p in hub.published("A")] == [(3, True)]
    assert [(p["version"], p["taken"]) for p in hub.unsent("A")] == [(4, None)]
    bench.online = True
    publish({**_rec(5), "sources": [], "windows": [], "git_remote": ""})
    assert client._project_sent == {PID: 5}
    old = types.SimpleNamespace()                            # 1.4.0's client
    fleet_bench.hub_publish(bench, old)({**_rec(6), "sources": [], "windows": [],
                                         "git_remote": ""})
    assert not hasattr(old, "_project_sent") and hub.record()["version"] == 6


def test_moved_measures_the_splits_of_one_scope():
    """``fleet.moved``, which every drag of the fleet tests checks: how far the
    splits of the workspace or of one group box moved, in points, and infinitely
    far when a drag changed the structure."""
    import copy

    def tree(top, inner):
        return {"format": 1, "areas": {"top": {"size": 1.0, "node": {
            "split": "h", "sizes": top, "items": [{"panel": "a"}, {"panel": "g"}]}}},
            "groups": {"g": {"areas": {"top": {"size": 1.0, "node": {
                "split": "h", "sizes": inner, "items": [{"panel": "x"}, {"panel": "y"}]}}}}}}
    t0 = tree([0.5, 0.5], [0.3, 0.7])
    assert fleet.moved(t0, tree([0.5, 0.5], [0.4, 0.6])) == 0.0
    assert fleet.moved(t0, tree([0.5, 0.5], [0.4, 0.6]), "g") == pytest.approx(10.0)
    assert fleet.moved(t0, tree([0.6, 0.4], [0.3, 0.7])) == pytest.approx(10.0)
    assert fleet.moved(t0, tree([0.6, 0.4], [0.3, 0.7]), "g") == 0.0
    swapped = copy.deepcopy(t0)
    swapped["groups"]["g"]["areas"]["top"]["node"]["split"] = "v"
    assert fleet.moved(t0, swapped, "g") == float("inf")
    assert fleet.moved(t0, swapped) == 0.0
